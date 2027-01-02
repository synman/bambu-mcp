"""
bambu-mcp-api — HTTP REST API server for the bambu-mcp MCP service.

Exposes the printer sessions over HTTP, mirroring the the print app container API.
Backed directly by session_manager / BambuPrinter — no dependency on the the print app
container.

Service details:
  Port:       Dynamically allocated from the shared ephemeral port pool (IANA RFC 6335
              range 49152–65535).  If BAMBU_API_PORT is set it is used as a preferred-port
              hint (tried first; rotates to next available pool port if taken).
  Bind:       0.0.0.0 (all interfaces).
  Base URL:   http://localhost:{port}/api  — call get_server_info() or GET /api/server_info
              to discover the actual port at runtime.
  Auth:       none. No route checks credentials.
  Swagger UI: http://localhost:{port}/api/docs
  OpenAPI:    http://localhost:{port}/api/openapi.json

Lifecycle:
  Auto-started by server.py _startup() when the MCP server initialises.
  start(port)  — launch in a background non-daemon thread; returns the bound port.
  stop()       — shut down the REST server and release the thread.
  is_running() — True when the server thread is alive.
  get_url()    — returns "http://localhost:{port}".
  get_port()   — returns the currently bound port integer (0 if not running).

Route inventory: build_openapi_document(), served at /api/openapi.json; published by
gen_docs.py as the REST API page of the bambu-printer-manager docs site.

Reference: the Swagger UI at /api/docs lists every route.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from html import escape as _html_escape
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote

import admin_gate
import logs
import public_url

log = logging.getLogger("bambu_mcp." + __name__)

# The MCP stdio transport exits when stdin closes (nohup / Claude Desktop shutdown).
# Python would then run logging.shutdown() via atexit, closing the file handler while
# the api_server non-daemon thread is still serving requests.  Unregistering it keeps
# all handlers open for the lifetime of the server thread.  The process is killed by
# the operator (SIGTERM/SIGKILL) so handler cleanup on exit is not needed.
import atexit as _atexit
_atexit.unregister(logging.shutdown)

# ── lazy imports (avoid import-time BPM cost) ─────────────────────────────────
_flask_app = None
_server_thread: threading.Thread | None = None
_werkzeug_server = None  # holds make_server instance for clean shutdown
_port: int = 0           # set by start(); 0 = not running
_zc_instance = None      # Zeroconf instance for mDNS service registration
_zc_info = None          # ServiceInfo registered with Zeroconf
_log_level_setter = None  # callable(level_name: str) -> str, injected by server.py
# Set by server.py from its __version__ before start(); None only if api_server runs without it.
SERVER_VERSION: str | None = None
_UPLOADS = os.environ.get("BAMBU_MCP_UPLOADS_DIR") or os.path.join(os.path.dirname(__file__), "uploads")


def _safe_upload_path(name: str) -> Path | None:
    """Resolve `name` to a file inside the uploads dir, or None if it escapes.

    Strips any directory components (both separator styles), then containment-
    checks the resolved path. A client-supplied name like '../../api_server.py'
    previously joined straight into `_UPLOADS`, giving arbitrary file write
    (upload_file_to_host) and arbitrary local-file read exfiltrated to the
    printer's SD card (upload_file_to_printer). Guards traversal only — every
    legal filename character ('+', spaces, unicode) passes through unchanged.
    """
    cleaned = os.path.basename(str(name).replace("\\", "/").strip())
    if not cleaned or cleaned in {".", ".."}:
        return None
    root = Path(_UPLOADS).resolve()
    candidate = (root / cleaned).resolve()
    return candidate if candidate.is_relative_to(root) else None


DEFAULT_PRINTER = os.environ.get("BAMBU_API_PRINTER", "")

# Failure-watch fields /api/monitoring_series serves from the job monitor's history rather than from the
# telemetry collector. The single definition: tools/url_factory.py imports it to validate the `field`
# argument of get_monitoring_series, so tool and route cannot disagree about what the route serves.
_HEALTH_FIELDS = ("frame_score", "lift", "remaining_min")

# Inclusive bounds of the JPEG quality /api/snapshot accepts (Pillow's meaningful range). Also imported by
# tools/url_factory.py so get_snapshot rejects the same values the route does.
_SNAPSHOT_QUALITY_MIN = 1
_SNAPSHOT_QUALITY_MAX = 100
# The only spelling of a quality the route reads as an integer: ASCII digits. int() alone also takes "5_0",
# non-ASCII digits, a sign and surrounding whitespace; the route answers all of them 400.
_SNAPSHOT_QUALITY_RE = re.compile(r"[0-9]{1,6}")


# ── OpenAPI helpers (lifted from the print app/api/openapi_local.py) ──────

def _infer_param_type(source: str, name: str) -> str:
    log.debug("_infer_param_type: name=%s", name)
    if re.search(rf"int\(\s*(?:request\.args|_rargs\(\))\.get\(\s*['\"]{ re.escape(name)}['\"]", source):
        return "integer"
    if re.search(rf"float\(\s*(?:request\.args|_rargs\(\))\.get\(\s*['\"]{ re.escape(name)}['\"]", source):
        return "number"
    if re.search(rf"(?:request\.args|_rargs\(\))\.get\(\s*['\"]{ re.escape(name)}['\"].*\)\s*==\s*['\"]true['\"]", source):
        return "boolean"
    return "string"


def _bpm_enum_names(enum_cls_path: str, exclude: list | None = None) -> list[str]:
    """Lazily import a bpm enum and return lowercase member names, excluding any in exclude."""
    try:
        import importlib
        module_path, cls_name = enum_cls_path.rsplit(".", 1)
        cls = getattr(importlib.import_module(module_path), cls_name)
        return [e.name.lower() for e in cls if e.name not in (exclude or [])]
    except Exception as exc:
        log.debug("bpm enum names unavailable; using an empty list: %s", type(exc).__name__)
        return []


def _bpm_enum_values(enum_cls_path: str, exclude: list | None = None) -> list:
    """Lazily import a bpm enum and return member values, excluding any in exclude."""
    try:
        import importlib
        module_path, cls_name = enum_cls_path.rsplit(".", 1)
        cls = getattr(importlib.import_module(module_path), cls_name)
        return [e.value for e in cls if e.value not in (exclude or [])]
    except Exception as exc:
        log.debug("bpm enum values unavailable; using an empty list: %s", type(exc).__name__)
        return []


# Fixed-value enum lists keyed by (endpoint_name, param_name).
# BPM-backed entries use _bpm_enum_names/_bpm_enum_values so new enum members
# are picked up automatically. Hardcoded lists are used only where no BPM enum exists.
_ROUTE_ENUM_VALUES: dict[tuple[str, str], list] = {
    # ── Print control ──────────────────────────────────────────────────────────
    ("set_speed_level",              "level"):         _bpm_enum_names("bpm.bambutools.SpeedLevel"),
    ("print_3mf",                    "plate"):         _bpm_enum_names("bpm.bambutools.PlateType", exclude=["NONE"]),
    ("print_3mf",                    "bl"):            ["off", "on", "auto"],
    ("print_3mf",                    "flow"):          ["off", "on", "auto"],
    ("print_3mf",                    "nozzle_offset"): ["off", "on", "auto"],
    ("print_3mf",                    "plate_clear"):   ["camera", "user"],
    ("plate_thumbnail",              "quality"):       ["preview", "standard", "full"],
    ("plate_topview",                "quality"):       ["preview", "standard", "full"],
    # ── Climate ────────────────────────────────────────────────────────────────
    ("set_light_state",              "state"):         ["on", "off"],
    # ── AI detectors ───────────────────────────────────────────────────────────
    ("set_spaghetti_detector",       "sensitivity"):   _bpm_enum_names("bpm.bambutools.DetectorSensitivity"),
    ("set_purgechutepileup_detector","sensitivity"):   _bpm_enum_names("bpm.bambutools.DetectorSensitivity"),
    ("set_nozzleclumping_detector",  "sensitivity"):   _bpm_enum_names("bpm.bambutools.DetectorSensitivity"),
    ("set_airprinting_detector",     "sensitivity"):   _bpm_enum_names("bpm.bambutools.DetectorSensitivity"),
    # ── Print options / AMS control ────────────────────────────────────────────
    ("set_print_option",             "option"):        _bpm_enum_names("bpm.bambutools.PrintOption"),
    ("send_ams_control_command",     "cmd"):           _bpm_enum_names("bpm.bambutools.AMSControlCommand"),
    ("set_ams_user_setting",         "setting"):       _bpm_enum_names("bpm.bambutools.AMSUserSetting"),
    # ── Hardware / nozzle ──────────────────────────────────────────────────────
    ("set_nozzle_details",           "nozzle_type"):   _bpm_enum_names("bpm.bambutools.NozzleType", exclude=["UNKNOWN"]),
    ("set_nozzle_details",           "nozzle_diameter"): _bpm_enum_values("bpm.bambutools.NozzleDiameter", exclude=[0.0]),
}


_PRINTER_DESC = "Printer name. Omit to use the default printer. Required. Use GET /api/default_printer to resolve the current default."

_ROUTE_PARAM_DESCRIPTIONS: dict[tuple[str, str], str] = {
    # ── Shared ─────────────────────────────────────────────────────────────────
    ("set_tool_target_temp",            "printer"):     _PRINTER_DESC,
    ("set_bed_target_temp",             "printer"):     _PRINTER_DESC,
    ("set_chamber_target_temp",         "printer"):     _PRINTER_DESC,
    ("set_aux_fan_speed_target",        "printer"):     _PRINTER_DESC,
    ("set_exhaust_fan_speed_target",    "printer"):     _PRINTER_DESC,
    ("set_fan_speed_target",            "printer"):     _PRINTER_DESC,
    ("set_light_state",                 "printer"):     _PRINTER_DESC,
    ("set_speed_level",                 "printer"):     _PRINTER_DESC,
    ("unload_filament",                 "printer"):     _PRINTER_DESC,
    ("load_filament",                   "printer"):     _PRINTER_DESC,
    ("refresh_spool_rfid",              "printer"):     _PRINTER_DESC,
    ("set_spool_details",               "printer"):     _PRINTER_DESC,
    ("resume_printing",                 "printer"):     _PRINTER_DESC,
    ("pause_printing",                  "printer"):     _PRINTER_DESC,
    ("stop_printing",                   "printer"):     _PRINTER_DESC,
    ("print_3mf",                       "printer"):     _PRINTER_DESC,
    ("skip_objects",                    "printer"):     _PRINTER_DESC,
    ("refresh_sdcard_3mf_files",        "printer"):     _PRINTER_DESC,
    ("get_sdcard_3mf_files",            "printer"):     _PRINTER_DESC,
    ("refresh_sdcard_contents",         "printer"):     _PRINTER_DESC,
    ("get_sdcard_contents",             "printer"):     _PRINTER_DESC,
    ("delete_sdcard_file",              "printer"):     _PRINTER_DESC,
    ("make_sdcard_directory",           "printer"):     _PRINTER_DESC,
    ("rename_sdcard_file",              "printer"):     _PRINTER_DESC,
    ("upload_file_to_printer",          "printer"):     _PRINTER_DESC,
    ("download_file_from_printer",      "printer"):     _PRINTER_DESC,
    ("set_buildplate_marker_detector",  "printer"):     _PRINTER_DESC,
    ("set_first_layer_inspection",      "printer"):     _PRINTER_DESC,
    ("set_spaghetti_detector",          "printer"):     _PRINTER_DESC,
    ("set_purgechutepileup_detector",   "printer"):     _PRINTER_DESC,
    ("set_nozzleclumping_detector",     "printer"):     _PRINTER_DESC,
    ("set_airprinting_detector",        "printer"):     _PRINTER_DESC,
    ("set_print_option",                "printer"):     _PRINTER_DESC,
    ("send_gcode",                      "printer"):     _PRINTER_DESC,
    ("send_ams_control_command",        "printer"):     _PRINTER_DESC,
    ("send_mqtt_command",               "printer"):     _PRINTER_DESC,
    ("set_ams_user_setting",            "printer"):     _PRINTER_DESC,
    ("set_nozzle_details",              "printer"):     _PRINTER_DESC,
    ("refresh_nozzles",                 "printer"):     _PRINTER_DESC,
    ("get_3mf_props_for_file",          "printer"):     _PRINTER_DESC,
    ("get_current_3mf_props",           "printer"):     _PRINTER_DESC,
    ("trigger_printer_refresh",         "printer"):     _PRINTER_DESC,
    ("toggle_active_tool",              "printer"):     _PRINTER_DESC,
    ("toggle_session",                  "printer"):     _PRINTER_DESC,
    ("get_printer_info",                "printer"):     _PRINTER_DESC,
    ("rename_printer",                  "printer"):     _PRINTER_DESC,
    ("clear_print_error",              "printer"):     _PRINTER_DESC,
    ("select_extrusion_calibration",   "printer"):     _PRINTER_DESC,
    ("extrusion_calibrations",         "printer"):     _PRINTER_DESC,
    ("turn_on_ams_dryer",              "printer"):     _PRINTER_DESC,
    ("turn_off_ams_dryer",             "printer"):     _PRINTER_DESC,
    ("get_detector_settings",          "printer"):     _PRINTER_DESC,
    # ── Climate ────────────────────────────────────────────────────────────────
    ("set_tool_target_temp",            "temp"):        "Target nozzle temperature in °C. Use 0 to turn off.",
    ("set_tool_target_temp",            "extruder"):    "Optional. 0=right nozzle, 1=left nozzle. Defaults to active tool if omitted.",
    ("set_bed_target_temp",             "temp"):        "Target bed temperature in °C. Use 0 to turn off.",
    ("set_chamber_target_temp",         "temp"):        "Target chamber temperature in °C. Use 0 to turn off.",
    ("set_aux_fan_speed_target",        "percent"):     "Aux fan speed 0–100%.",
    ("set_exhaust_fan_speed_target",    "percent"):     "Exhaust fan speed 0–100%.",
    ("set_fan_speed_target",            "percent"):     "Part cooling fan speed 0–100%.",
    ("set_light_state",                 "state"):       "Light state.",
    # ── Print control ──────────────────────────────────────────────────────────
    ("set_speed_level",                 "level"):       "Print speed profile.",
    ("load_filament",                   "slot"):        "AMS slot index (0–3).",
    ("load_filament",                   "ams_id"):      "Internal AMS unit ID. AMS 2 Pro starts at 0; AMS HT starts at 128. Default 0.",
    ("unload_filament",                 "ams_id"):      "Internal AMS unit ID (or external holder 254/255) to unload from. Default: the active tray's unit, else 0.",
    ("refresh_spool_rfid",              "slot_id"):     "Slot index within the AMS unit (0–3).",
    ("refresh_spool_rfid",              "ams_id"):      "AMS unit index (0-based).",
    ("print_3mf",                       "filename"):    "Full SD card path to the .3mf file (e.g. /_jobs/myprint.gcode.3mf).",
    ("print_3mf",                       "platenum"):    "Plate number within the .3mf project (1-based).",
    ("print_3mf",                       "plate"):       "Build plate surface type.",
    ("print_3mf",                       "use_ams"):     "Print from the AMS. With no ams_mapping the mapping is resolved from the loaded spools by type and colour; the request is refused (400) when a filament has no loaded match. With use_ams=false the plate's own extruder assignment picks the external holder, and a dual-nozzle plate with no extruder map is refused (400).",
    ("print_3mf",                       "ams_mapping"): "JSON array indexed by 1-based filament id, each an absolute tray id (4-slot AMS ams_id*4+slot, AMS HT 128+slot, -1 unused), e.g. [1,-1,128]. An external holder (254, 255) may stand beside AMS trays, e.g. [128,-1,-1,255]; a list of holders and -1 only prints without the AMS. A number that is no tray is refused (400). Omit to resolve from the loaded spools — the project file carries no usable mapping.",
    ("print_3mf",                       "bl"):          "Bed leveling before printing. auto runs a quick check and skips it when it is not needed. true and false still work. Default off.",
    ("print_3mf",                       "flow"):        "Flow dynamics calibration before printing. auto skips it when the filament was calibrated recently. true and false still work. Default off.",
    ("print_3mf",                       "nozzle_offset"): "Nozzle offset calibration before printing, on printers with two nozzles. Others ignore it. Default auto.",
    ("print_3mf",                       "plate_clear"): "Who says the build plate is clear. camera: check_plate was called since the last job and its picture was looked at. user: a person looked. Refused (409) when empty, or when camera has no look that counts.",
    ("print_3mf",                       "tl"):          "Record a timelapse of the print.",
    ("skip_objects",                    "objects"):     "Comma-separated list of object identify_id values to skip.",
    # ── Spool / AMS ────────────────────────────────────────────────────────────
    ("set_spool_details",               "tray_id"):       "Absolute tray ID: ams_id × 4 + slot (0–3), or ams_id (128 and up) for AMS HT. External spool: 254 (single-nozzle printer, or the left holder of a dual-nozzle printer) or 255 (right holder).",
    ("set_spool_details",               "tray_info_idx"): "Bambu filament catalog ID (e.g. GFA00). Use 'no_filament' to clear.",
    ("set_spool_details",               "tray_id_name"):  "Filament brand/product name label.",
    ("set_spool_details",               "tray_type"):     "Filament type string (e.g. PLA, PETG, ABS).",
    ("set_spool_details",               "tray_color"):    "Filament color as RRGGBB hex (e.g. FF0000).",
    ("set_spool_details",               "nozzle_temp_min"): "Minimum nozzle temperature in °C. Pass -1 to keep existing.",
    ("set_spool_details",               "nozzle_temp_max"): "Maximum nozzle temperature in °C. Pass -1 to keep existing.",
    ("send_ams_control_command",        "cmd"):          "AMS control command.",
    ("send_ams_control_command",        "resume_print"): "With RESUME, also resume the print (default true). false answers a load prompt.",
    ("set_ams_user_setting",            "setting"):      "AMS user setting to toggle.",
    ("set_ams_user_setting",            "enabled"):      "Enable or disable the setting.",
    # ── File management ────────────────────────────────────────────────────────
    ("delete_sdcard_file",              "file"):        "Full SD card path of the file to delete.",
    ("make_sdcard_directory",           "dir"):         "Full SD card path of the directory to create.",
    ("rename_sdcard_file",              "src"):         "Current full SD card path.",
    ("rename_sdcard_file",              "dest"):        "New full SD card path.",
    ("upload_file_to_printer",          "src"):         "Local filename as uploaded via multipart POST to the host.",
    ("upload_file_to_printer",          "dest"):        "Destination path on the printer SD card.",
    ("download_file_from_printer",      "src"):         "Full SD card path of the file to download.",
    ("get_3mf_props_for_file",          "file"):        "Full SD card path to the .3mf file.",
    ("get_3mf_props_for_file",          "plate"):       "Plate number within the .3mf project (1-based). Returns one plate per call — use GET /api/get_all_3mf_props_for_file to fetch every plate in a single call.",
    ("get_all_3mf_props_for_file",      "file"):        "Full SD card path to the .3mf file.",
    ("get_all_3mf_props_for_file",      "include_images"): "true to include each plate's thumbnail and top-view images as data URIs. Default false.",
    ("get_file_info_route",             "file"):        "Full SD card path to the file or folder.",
    ("plate_thumbnail",                 "file"):        "Full SD card path to the .3mf file.",
    ("plate_thumbnail",                 "plate"):       "Plate number within the .3mf project (1-based). Default 1.",
    ("plate_thumbnail",                 "quality"):     "Image size tier. Default standard.",
    ("plate_topview",                   "file"):        "Full SD card path to the .3mf file.",
    ("plate_topview",                   "plate"):       "Plate number within the .3mf project (1-based). Default 1.",
    ("plate_topview",                   "quality"):     "Image size tier. Default standard.",
    ("preview_ams_mapping_route",       "file"):        "Full SD card path to the .3mf file.",
    ("preview_ams_mapping_route",       "plate"):       "Plate number within the .3mf project (1-based). Default 1.",
    ("get_user_pref",                   "printer"):     "Printer name the preference belongs to.",
    ("get_user_pref",                   "key"):         "Preference key, e.g. bed_leveling or ams0:target_temp.",
    ("set_user_pref",                   "printer"):     "Printer name the preference belongs to.",
    ("set_user_pref",                   "key"):         "Preference key, e.g. bed_leveling or ams0:target_temp.",
    ("set_user_pref",                   "value"):       "Value to store. Send a JSON body to keep its type; a form or query value is stored as a string.",
    ("set_user_pref",                   "user_permission"): "Must be the JSON boolean true to store a key ending in :watch_light; ignored for other keys.",
    # ── AI detectors ───────────────────────────────────────────────────────────
    ("set_buildplate_marker_detector",  "enabled"):     "Enable or disable the detector.",
    ("set_first_layer_inspection",      "enabled"):     "Enable or disable first-layer LiDAR/camera inspection.",
    ("set_spaghetti_detector",          "enabled"):     "Enable or disable the detector.",
    ("set_spaghetti_detector",          "sensitivity"): "Detection sensitivity.",
    ("set_purgechutepileup_detector",   "enabled"):     "Enable or disable the detector.",
    ("set_purgechutepileup_detector",   "sensitivity"): "Detection sensitivity.",
    ("set_nozzleclumping_detector",     "enabled"):     "Enable or disable the detector.",
    ("set_nozzleclumping_detector",     "sensitivity"): "Detection sensitivity.",
    ("set_airprinting_detector",        "enabled"):     "Enable or disable the detector.",
    ("set_airprinting_detector",        "sensitivity"): "Detection sensitivity.",
    # ── Print options ──────────────────────────────────────────────────────────
    ("set_print_option",                "option"):      "Print option to toggle.",
    ("set_print_option",                "enabled"):     "Enable or disable the option.",
    # ── G-code ─────────────────────────────────────────────────────────────────
    ("send_gcode",                      "gcode"):       "G-code commands to send. Use | as a newline separator for multiple commands.",
    # ── Clear print error ──────────────────────────────────────────────────────
    ("clear_print_error",              "print_error"): "Integer error code to clear. Pass 0 to clear any active error.",
    ("clear_print_error",              "subtask_id"):  "Subtask ID of the failed job (from get_job_info). Pass empty string if not known.",
    # ── Extrusion calibration ──────────────────────────────────────────────────
    ("select_extrusion_calibration",   "tray_id"):     "Absolute tray ID: ams_id × 4 + slot (0–3), or ams_id (128 and up) for AMS HT. External spool: 254 (single-nozzle printer, or the left holder of a dual-nozzle printer) or 255 (right holder).",
    ("select_extrusion_calibration",   "cali_idx"):    "Calibration profile index to activate. Use -1 for automatic best-match.",
    # ── AMS dryer ─────────────────────────────────────────────────────────────
    ("turn_on_ams_dryer",              "ams_id"):      "Internal AMS unit ID (chip_id). AMS 2 Pro starts at 0; AMS HT starts at 128.",
    ("turn_on_ams_dryer",              "target_temp"): "Target drying temperature in °C (default 55).",
    ("turn_on_ams_dryer",              "duration_hours"): "Drying duration in hours (default 4).",
    ("turn_off_ams_dryer",             "ams_id"):      "Internal AMS unit ID (chip_id).",
    # ── Raw MQTT ───────────────────────────────────────────────────────────────
    ("send_mqtt_command",               "command_json"): "Valid JSON string matching the Bambu Lab MQTT command schema.",
    # ── Nozzle hardware ────────────────────────────────────────────────────────
    ("set_nozzle_details",              "nozzle_diameter"): "Nozzle diameter in mm.",
    ("set_nozzle_details",              "nozzle_type"):     "Nozzle material type.",
    # ── System ─────────────────────────────────────────────────────────────────
    ("rename_printer",                  "new_name"):        "New display name to set on the printer firmware (visible on touchscreen and in Bambu Studio).",
}


def _extract_query_params(view_func: Callable) -> list[dict]:
    log.debug("_extract_query_params: func=%s", view_func.__name__)
    try:
        source = inspect.getsource(view_func)
    except OSError as exc:
        log.debug("view source unavailable; no query parameters listed: %s", type(exc).__name__)
        return []
    matches = re.findall(
        r"(?:request\.args|_rargs\(\))\.get\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*([^\)]+))?\)",
        source,
    )
    seen: set[str] = set()
    params: list[dict] = []
    for name, default_expr in matches:
        if not name or name in seen:
            continue
        seen.add(name)
        params.append({
            "name": name,
            "in": "query",
            "required": default_expr.strip() == "",
            "schema": {"type": _infer_param_type(source, name)},
        })
    log.debug("_extract_query_params: → %d params", len(params))
    return params


_ROUTE_TAGS: dict[str, str] = {
    # System
    "health_check": "System",
    "list_printers": "System",
    "default_printer": "System",
    "get_printer_info": "System",
    "trigger_printer_refresh": "System",
    "toggle_session": "System",
    "session_status": "System",
    "dump_log": "System",
    "truncate_log": "System",
    "log_level": "System",
    "set_log_level": "System",
    "server_info": "System",
    "get_openapi_spec": "System",
    "api_docs": "System",
    # Climate
    "set_tool_target_temp": "Climate",
    "set_bed_target_temp": "Climate",
    "set_chamber_target_temp": "Climate",
    "set_aux_fan_speed_target": "Climate",
    "set_exhaust_fan_speed_target": "Climate",
    "set_fan_speed_target": "Climate",
    "set_light_state": "Climate",
    "toggle_active_tool": "Climate",
    # Print Control
    "resume_printing": "Print Control",
    "pause_printing": "Print Control",
    "stop_printing": "Print Control",
    "print_3mf": "Print Control",
    "skip_objects": "Print Control",
    "set_speed_level": "Print Control",
    "send_gcode": "Print Control",
    "send_mqtt_command": "Print Control",
    "clear_print_error": "Print Control",
    # AMS & Filament
    "load_filament": "AMS & Filament",
    "unload_filament": "AMS & Filament",
    "refresh_spool_rfid": "AMS & Filament",
    "set_spool_details": "AMS & Filament",
    "send_ams_control_command": "AMS & Filament",
    "set_ams_user_setting": "AMS & Filament",
    "set_spool_k_factor": "AMS & Filament",
    "select_extrusion_calibration": "AMS & Filament",
    "extrusion_calibrations": "AMS & Filament",
    "turn_on_ams_dryer": "AMS & Filament",
    "turn_off_ams_dryer": "AMS & Filament",
    # Hardware
    "set_nozzle_details": "Hardware",
    "refresh_nozzles": "Hardware",
    "set_buildplate_marker_detector": "Hardware",
    "set_first_layer_inspection": "Hardware",
    "set_spaghetti_detector": "Hardware",
    "set_purgechutepileup_detector": "Hardware",
    "set_nozzleclumping_detector": "Hardware",
    "set_airprinting_detector": "Hardware",
    "set_print_option": "Hardware",
    "get_detector_settings": "Hardware",
    "rename_printer": "System",
    # Files
    "refresh_sdcard_3mf_files": "Files",
    "get_sdcard_3mf_files": "Files",
    "refresh_sdcard_contents": "Files",
    "get_sdcard_contents": "Files",
    "delete_sdcard_file": "Files",
    "make_sdcard_directory": "Files",
    "rename_sdcard_file": "Files",
    "upload_file_to_host": "Files",
    "upload_file_to_printer": "Files",
    "download_file_from_printer": "Files",
    "get_3mf_props_for_file": "Files",
    "get_all_3mf_props_for_file": "Files",
    "get_file_info_route": "Files",
    "plate_thumbnail": "Files",
    "plate_topview": "Files",
    "preview_ams_mapping_route": "Files",
    "get_current_3mf_props": "Files",
    # Camera
    "analyze_active_job": "Camera",
}

_ROUTE_EXAMPLES: dict[str, dict] = {
    "health_check": {
        "response": {"status": "success", "printer": {"gcode_state": "RUNNING", "print_percentage": 42, "nozzle_temp": 220, "bed_temp": 35}},
        "params": {"printer": "H2D"},
    },
    "list_printers": {
        "params": {},
        "response": {"printers": [{"name": "H2D", "connected": True, "session_active": True}], "total": 1},
    },
    "default_printer": {
        "params": {},
        "response": {"status": "success", "printer": "H2D", "source": "env_var", "connected_printers": ["H2D", "A1"]},
    },
    "get_printer_info": {
        "response": {"gcode_state": "RUNNING", "print_percentage": 42, "nozzle_temp": 220, "nozzle_temp_target": 220, "bed_temp": 35, "bed_temp_target": 35, "chamber_temp": 21, "speed_level": "standard"},
        "params": {"printer": "H2D"},
    },
    "rename_printer": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "new_name": "My Printer"},
    },
    "toggle_active_tool": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "set_tool_target_temp": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "temp": "220", "extruder": 0},
    },
    "set_bed_target_temp": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "temp": "35"},
    },
    "set_chamber_target_temp": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "temp": "45"},
    },
    "set_aux_fan_speed_target": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "percent": "70"},
    },
    "set_exhaust_fan_speed_target": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "percent": "50"},
    },
    "set_fan_speed_target": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "percent": "100"},
    },
    "set_light_state": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "state": "on"},
    },
    "set_speed_level": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "level": "standard"},
    },
    "unload_filament": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "load_filament": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "slot": "0", "ams_id": "128"},
    },
    "refresh_spool_rfid": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "slot_id": "2", "ams_id": "0"},
    },
    "set_spool_details": {
        "response": {"status": "success"},
        "params": {
            "printer": "H2D",
            "tray_id": "1",
            "tray_info_idx": "GFA00",
            "tray_id_name": "Bambu PLA Basic",
            "tray_type": "PLA",
            "tray_color": "FF0000",
            "nozzle_temp_min": "190",
            "nozzle_temp_max": "240",
        },
    },
    "resume_printing": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "pause_printing": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "stop_printing": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "clear_print_error": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "print_error": "0", "subtask_id": ""},
    },
    "print_3mf": {
        "response": {"status": "success"},
        "params": {
            "printer": "H2D",
            "filename": "/_jobs/myprint.gcode.3mf",
            "platenum": "1",
            "plate": "TEXTURED_PLATE",
            "use_ams": "true",
            "ams_mapping": "",
            "bl": "on",
            "flow": "off",
            "nozzle_offset": "auto",
            "tl": "false",
            "plate_clear": "user",
        },
    },
    "skip_objects": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "objects": "1,3"},
    },
    "refresh_sdcard_3mf_files": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "get_sdcard_3mf_files": {
        "response": ["/_jobs/myprint.gcode.3mf", "/cache/calibration.gcode.3mf"],
        "params": {"printer": "H2D"},
    },
    "refresh_sdcard_contents": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "get_sdcard_contents": {
        "response": {"/": ["_jobs", "cache"], "/_jobs": ["myprint.gcode.3mf"]},
        "params": {"printer": "H2D"},
    },
    "delete_sdcard_file": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf"},
    },
    "make_sdcard_directory": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "dir": "/_jobs/archive"},
    },
    "rename_sdcard_file": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "src": "/_jobs/old.gcode.3mf", "dest": "/_jobs/new.gcode.3mf"},
    },
    "upload_file_to_host": {
        "response": {"status": "success", "filename": "myprint.gcode.3mf"},
        "params": {},
    },
    "upload_file_to_printer": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "src": "myprint.gcode.3mf", "dest": "/_jobs/myprint.gcode.3mf"},
    },
    "download_file_from_printer": {
        "response": {},
        "params": {"printer": "H2D", "src": "/_jobs/myprint.gcode.3mf"},
    },
    "set_buildplate_marker_detector": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "enabled": "true"},
    },
    "set_first_layer_inspection": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "enabled": "true"},
    },
    "set_spaghetti_detector": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "enabled": "true", "sensitivity": "medium"},
    },
    "set_purgechutepileup_detector": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "enabled": "true", "sensitivity": "medium"},
    },
    "set_nozzleclumping_detector": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "enabled": "true", "sensitivity": "medium"},
    },
    "set_airprinting_detector": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "enabled": "true", "sensitivity": "medium"},
    },
    "get_detector_settings": {
        "response": {
            "spaghetti_detector": {"enabled": True, "sensitivity": "medium", "supported": True},
            "buildplate_marker_detector": {"enabled": True, "supported": True},
            "airprinting_detector": {"enabled": True, "sensitivity": "medium", "supported": True},
            "purgechutepileup_detector": {"enabled": True, "sensitivity": "medium", "supported": True},
            "nozzleclumping_detector": {"enabled": True, "sensitivity": "medium", "supported": True},
            "nozzle_blob_detect": {"enabled": False, "supported": True},
            "air_print_detect": {"enabled": False, "supported": True},
        },
        "params": {"printer": "H2D"},
    },
    "set_print_option": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "option": "AUTO_RECOVERY", "enabled": "true"},
    },
    "send_gcode": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "gcode": "G28|G1 X100 Y100 F3000"},
    },
    "send_mqtt_command": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "command_json": '{"print":{"command":"pause"}}'},
    },
    "send_ams_control_command": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "cmd": "RESUME"},
    },
    "extrusion_calibrations": {
        "response": {
            "calibrations": [{"cali_idx": 2, "extruder_id": 0, "filament_id": "GFB00", "k_value": "0.024000",
                              "name": "Right Nozzle_HF_Bambu ABS", "nozzle_diameter": "0.6", "nozzle_id": "HH00-0.6"}],
            "trays": [{"id": 2, "ams_id": 0, "slot_id": 2, "type": "ABS", "tray_info_idx": "GFB00", "cali_idx": 2, "k": 0.024}],
        },
        "params": {"printer": "H2D"},
    },
    "select_extrusion_calibration": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "tray_id": "0", "cali_idx": "-1"},
    },
    "turn_on_ams_dryer": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "ams_id": "0", "target_temp": "55", "duration_hours": "4"},
    },
    "turn_off_ams_dryer": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "ams_id": "0"},
    },
    "set_ams_user_setting": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "setting": "CALIBRATE_REMAIN_FLAG", "enabled": "true"},
    },
    "set_nozzle_details": {
        "response": {"status": "success"},
        "params": {"printer": "H2D", "nozzle_diameter": "0.4", "nozzle_type": "HARDENED_STEEL"},
    },
    "refresh_nozzles": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "get_3mf_props_for_file": {
        "response": {
            "id": "myprint",
            "plates": [1],
            "filaments": [{"type": "PLA", "color": "FF0000", "nozzle_temp_min": 190, "nozzle_temp_max": 240}],
        },
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf", "plate": "1"},
    },
    "get_all_3mf_props_for_file": {
        "response": [{"plate_num": 1, "id": "myprint"}, {"plate_num": 2, "id": "myprint"}],
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf", "include_images": "false"},
    },
    "get_file_info_route": {
        "response": {"file": {"id": "/_jobs/myprint.gcode.3mf", "name": "myprint.gcode.3mf", "size": 1048576, "timestamp": 1784080200.0}},
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf"},
    },
    "plate_thumbnail": {
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf", "plate": "1", "quality": "standard"},
    },
    "plate_topview": {
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf", "plate": "1", "quality": "standard"},
    },
    "preview_ams_mapping_route": {
        "params": {"printer": "H2D", "file": "/_jobs/myprint.gcode.3mf", "plate": "1"},
    },
    "session_status": {
        "response": {"name": "H2D", "connected": True, "service_state": "CONNECTED", "session_active": True},
        "params": {"printer": "H2D"},
    },
    "get_current_3mf_props": {
        "response": {"id": "myprint", "status": "success", "plates": [1]},
        "params": {"printer": "H2D"},
    },
    "trigger_printer_refresh": {
        "response": {"status": "success"},
        "params": {"printer": "H2D"},
    },
    "toggle_session": {
        "response": {"status": "success", "state": "CONNECTED"},
        "params": {"printer": "H2D"},
    },
    "dump_log": {
        "response": "2024-01-01 12:00:00 INFO bambu-mcp started\n2024-01-01 12:00:01 INFO printer H2D connected",
        "params": {},
    },
    "truncate_log": {
        "response": {"status": "success"},
        "params": {},
    },
    "server_info": {
        "response": {
            "api_port": 49153,
            "api_url": "http://localhost:49153/api",
            "pool_start": 49152,
            "pool_end": 49351,
            "pool_size": 200,
            "pool_available": 198,
            "pool_claimed": [49153, 49154],
            "stream_count": 1,
            "streams": {"H2D": {"port": 49154, "url": "http://localhost:49154/"}},
        },
        "params": {},
    },
    "analyze_active_job": {
        "response": {
            "state": "clear",
            "reason": "",
            "stage": "",
            "detail": "",
            "judged": 34,
            "lift": -0.12,
            "print_lift": -0.08,
            "run_id": "1798875397-job-1",
            "frame_score": 0.21,
            "boxes": [{"confidence": 0.21, "cx": 840, "cy": 540, "w": 10, "h": 10, "on_bed": True}],
            "frame_width": 1680,
            "frame_height": 1080,
            "frame_error": None,
            "job_name": "benchy.3mf",
            "gcode_state": "RUNNING",
            "layer": 32,
            "total_layers": 120,
            "progress_pct": 27,
            "remaining_min": 41,
            "layer_stall_minutes": 0.4,
            "telemetry_age_s": 1.2,
            "printer_detectors": {"spaghetti_detector": "on, low", "airprinting_detector": "off",
                                  "purgechutepileup_detector": "on, medium"},
            "last": None,
            "timestamp": "2026-03-08T12:00:00+00:00",
            "picture_jpg": "data:image/jpeg;base64,...",
        },
        "params": {"printer": "H2D", "categories": "X"},
    },
    "get_openapi_spec": {
        "response": {"openapi": "3.0.3", "info": {"title": "bambu-mcp API", "version": "1.0.0"}},
        "params": {},
    },
    "api_docs": {
        "response": {},
        "params": {},
    },
}

_TAG_DESCRIPTIONS: dict[str, str] = {
    "System": "Health, session management, logging, and server information.",
    "Climate": "Temperature targets, fan speeds, chamber light, and active tool selection.",
    "Print Control": "Start, pause, resume, stop, speed, skip objects, and raw G-code.",
    "AMS & Filament": "Filament loading, unloading, spool metadata, RFID refresh, and AMS settings.",
    "Hardware": "Nozzle configuration, AI vision detectors, and print option flags.",
    "Files": "SD card file listing, upload, download, delete, rename, and 3MF project metadata.",
    "Camera": "Live camera snapshot, active job state report, and stream control.",
}


def build_openapi_document(flask_app) -> dict:
    log.debug("build_openapi_document: called")
    _api_version = SERVER_VERSION

    paths: dict = {}
    for rule in sorted(flask_app.url_map.iter_rules(), key=lambda r: r.rule):
        if not rule.rule.startswith("/api/"):
            continue
        if rule.endpoint == "static":
            continue
        vf = flask_app.view_functions[rule.endpoint]
        params = _extract_query_params(vf)
        ep = rule.endpoint
        ex = _ROUTE_EXAMPLES.get(ep, {})
        param_examples = ex.get("params", {})
        resp_example = ex.get("response")

        # Inject the `printer` parameter for any route that calls _get_printer().
        # The param is consumed inside _get_printer() so _extract_query_params
        # never finds it in the view function source.
        try:
            vf_source = inspect.getsource(vf)
        except OSError as exc:
            log.debug("view source unavailable; printer parameter check skipped: %s", type(exc).__name__)
            vf_source = ""
        if "_get_printer(" in vf_source and not any(p["name"] == "printer" for p in params):
            printer_param: dict = {
                "name": "printer",
                "in": "query",
                "required": True,
                "schema": {"type": "string"},
                "description": _PRINTER_DESC,
            }
            pex = ex.get("params", {}).get("printer")
            if pex is not None:
                printer_param["schema"]["example"] = pex
            params = [printer_param] + params

        # Enrich each extracted parameter schema with a realistic example value
        # and enum list (renders as <select> in Swagger UI)
        for p in params:
            pex = param_examples.get(p["name"])
            if pex is not None:
                p["schema"]["example"] = pex
            enum_vals = _ROUTE_ENUM_VALUES.get((ep, p["name"]))
            if enum_vals:
                p["schema"]["enum"] = enum_vals
            pdesc = _ROUTE_PARAM_DESCRIPTIONS.get((ep, p["name"]))
            if pdesc:
                p["description"] = pdesc

        # Build full description from the complete docstring (all lines, stripped)
        raw_doc = vf.__doc__ or ""
        doc_lines = [line.strip() for line in raw_doc.strip().splitlines()]
        summary = doc_lines[0] if doc_lines else ep.replace("_", " ")
        description = "\n".join(doc_lines).strip()

        tag = _ROUTE_TAGS.get(ep, "System")

        resp_schema: dict = {"type": "object"}
        if resp_example is not None:
            resp_schema["example"] = resp_example
        resp_content = {"application/json": {"schema": resp_schema}}

        ops = paths.setdefault(rule.rule, {})
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            op: dict = {
                "operationId": ep,
                "summary": summary,
                "description": description,
                "tags": [tag],
                "responses": {"200": {"description": "Success", "content": resp_content}},
            }
            if params and method in ("GET", "DELETE"):
                op["parameters"] = params
            elif params and method in ("POST", "PATCH"):
                # Build OpenAPI requestBody from the extracted params
                properties: dict = {}
                required_props: list[str] = []
                for p in params:
                    schema = dict(p.get("schema", {}))
                    prop: dict = {"type": schema.get("type", "string")}
                    if "enum" in schema:
                        prop["enum"] = schema["enum"]
                    if "example" in schema:
                        prop["example"] = schema["example"]
                    if p.get("description"):
                        prop["description"] = p["description"]
                    properties[p["name"]] = prop
                    if p.get("required"):
                        required_props.append(p["name"])
                body_schema: dict = {"type": "object", "properties": properties}
                if required_props:
                    body_schema["required"] = required_props
                op["requestBody"] = {
                    "content": {
                        "application/x-www-form-urlencoded": {"schema": body_schema},
                        "application/json": {"schema": body_schema},
                    }
                }
            elif params:
                op["parameters"] = params
            ops[method.lower()] = op

    doc = {
        "openapi": "3.0.3",
        "info": {
            "title": "bambu-mcp API",
            "version": _api_version,
            "description": "Bambu printer REST API backed by bambu-mcp session_manager.",
        },
        "tags": [{"name": name, "description": desc} for name, desc in _TAG_DESCRIPTIONS.items()],
        "paths": paths,
    }
    log.debug("build_openapi_document: → %d paths", len(paths))
    return doc


def swagger_ui_html(spec_url: str) -> str:
    log.debug("swagger_ui_html: spec_url=%s", spec_url)
    return f"""<!doctype html>
<html><head>
  <meta charset="utf-8"/>
  <title>bambu-mcp API Docs</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css"/>
</head><body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>window.ui=SwaggerUIBundle({{url:"{spec_url}",dom_id:"#swagger-ui",deepLinking:true,persistAuthorization:true}});</script>
</body></html>"""


# ── Printer resolver ───────────────────────────────────────────────────────────

def _get_printer(request_args=None):
    """Return (printer, name) for the request, or (None, None) if unavailable."""
    log.debug("_get_printer: called")
    from session_manager import session_manager
    name = (request_args or {}).get("printer", "") or DEFAULT_PRINTER
    if not name:
        names = session_manager.list_connected()
        name = names[0] if names else ""
    if not name:
        log.warning("_get_printer: no connected printers")
        return None, None
    p = session_manager.get_printer(name)
    if p is None:
        log.warning("_get_printer: printer '%s' not found", name)
    log.debug("_get_printer: → name=%s printer=%s", name, p)
    return p, name


# ── Flask app factory ──────────────────────────────────────────────────────────

def _build_app():
    log.debug("_build_app: called")
    try:
        from flask import Flask, Response, jsonify, request, send_from_directory
        from flask_cors import CORS
    except ImportError as e:
        log.error("_build_app: flask/flask_cors not available: %s", e, exc_info=True)
        return None

    app = Flask("bambu_mcp_api")
    CORS(app)
    os.makedirs(_UPLOADS, exist_ok=True)

    def _ok(**kwargs):
        return jsonify({"status": "success", **kwargs})

    def _err(msg, code=HTTPStatus.INTERNAL_SERVER_ERROR):
        return jsonify({"status": "error", "reason": msg}), code

    def _rargs():
        """Merge query-string params, form body, and JSON body into one dict.

        Works for GET, POST, PATCH, and DELETE.
        Note: For DELETE and PATCH, params typically come via query string or JSON body;
        Flask does not populate request.form for DELETE/PATCH with application/json.
        """
        merged = dict(request.values)  # request.args + request.form
        if request.is_json:
            merged.update(request.get_json(silent=True) or {})
        return merged

    @app.before_request
    def _admin_gate():
        logs.check()
        refusal = admin_gate.rest_refusal(request.method, request.path, request.headers.get("Authorization"))
        return _err(refusal, HTTPStatus.FORBIDDEN) if refusal else None

    @app.route("/api/generated")
    def generated():
        """Return a page or image a tool wrote: plate viewer, plate layout, last judged picture, photo or flow report.

        Query parameters:
          file: the file name from the tool's url (required)
        """
        path = public_url.generated_file(request.args.get("file", ""))
        if path is None:
            return _err("no such generated file", HTTPStatus.NOT_FOUND)
        return send_from_directory(str(path.parent), path.name)

    # ── state ──────────────────────────────────────────────────────────────────

    @app.route("/api/openapi.json")
    def get_openapi_spec():
        """Return the OpenAPI 3.0 specification for this API.

        Add ?pretty=true for indented JSON (~168 KB). Useful for inspecting large
        payloads and for testing gzip compression against over-threshold text responses.
        """
        import json as _json
        log.debug("get_openapi_spec: called")
        doc = build_openapi_document(app)
        log.debug("get_openapi_spec: → %d paths", len(doc["paths"]))
        if request.args.get("pretty", "").lower() in ("true", "1", "yes"):
            return Response(
                _json.dumps(doc, indent=2),
                mimetype="application/json",
            )
        return jsonify(doc)

    @app.route("/api/docs")
    @app.route("/api/docs/")
    def api_docs():
        """Serve Swagger UI for interactive API exploration."""
        log.debug("api_docs: called")
        html = swagger_ui_html("/api/openapi.json")
        log.debug("api_docs: → %d bytes", len(html))
        return Response(html, mimetype="text/html")

    @app.route("/api/filament_catalog")
    def filament_catalog():
        """Return the full filament profile catalog as a JSON array.

        Each entry contains: tray_info_idx, name, vendor, filament_type,
        nozzle_temp_min, nozzle_temp_max, hot_plate_temp.

        No printer parameter required — this is static reference data from BPM.
        """
        log.debug("filament_catalog: called")
        from bpm.bambucommands import FILAMENT_CATALOG as _catalog
        return jsonify(_catalog)

    @app.route("/api/printer")
    def get_printer_info():
        """Return full printer state as JSON."""
        log.debug("get_printer_info: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            log.warning("get_printer_info: no printer")
            return _err("no printer connected", HTTPStatus.NOT_MODIFIED)
        if not p.recent_update:
            log.warning("get_printer_info: no recent update")
            return _err("no data yet", HTTPStatus.NOT_MODIFIED)
        result = p.toJson()
        log.debug("get_printer_info: → ok")
        return jsonify(result)

    @app.route("/api/health_check")
    def health_check():
        """Return health status and full printer state."""
        log.debug("health_check: called")
        p, _ = _get_printer(_rargs())
        if p is None or not p.recent_update:
            log.warning("health_check: not ready")
            return _err("no data", HTTPStatus.INTERNAL_SERVER_ERROR)
        result = {"status": "success", "printer": p.toJson()}
        log.debug("health_check: → ok")
        return jsonify(result)

    @app.route("/api/printers")
    def list_printers():
        """Return all configured printers and their current connection status.

        No printer parameter required — this is server-level discovery data.

        Response fields:
        - `printers`: list of dicts, each with `name`, `connected`, `session_active`
        - `total`: count of configured printers

        Use this route to discover which printer names are available before calling
        printer-specific routes. Equivalent to the MCP `get_configured_printers()` tool.
        """
        log.debug("list_printers: called")
        from tools.management import get_configured_printers as _get_configured
        result = _get_configured()
        log.debug("list_printers: → %d printers", result.get("total", 0))
        return jsonify(result)

    @app.route("/api/default_printer")
    def default_printer():
        """Return the printer that would be targeted by a request with no explicit printer parameter.

        Resolves the default printer using the same three-tier logic as all printer-specific routes:
        1. `printer` query parameter (explicit — always wins)
        2. `BAMBU_API_PRINTER` environment variable
        3. First entry in the connected printers list (non-deterministic — use explicit targeting)

        Use this route to discover which printer to pass as the `printer` parameter on write routes.
        The `printer` parameter is required on all printer-specific routes; this route provides the
        discovery mechanism.

        Response fields:
        - `printer`: resolved printer name, or null if no printers are connected
        - `source`: resolution path — "explicit", "env_var", "first_connected", or "none"
        - `connected_printers`: all currently connected printer names
        """
        log.debug("default_printer: called")
        from session_manager import session_manager
        args = _rargs()
        explicit = args.get("printer", "")
        connected = session_manager.list_connected()

        if explicit:
            source = "explicit"
            name = explicit
        elif DEFAULT_PRINTER:
            source = "env_var"
            name = DEFAULT_PRINTER
        elif connected:
            source = "first_connected"
            name = connected[0]
        else:
            source = "none"
            name = None

        log.debug("default_printer: → name=%s source=%s", name, source)
        return _ok(printer=name, source=source, connected_printers=connected)

    # ── tool / thermal ─────────────────────────────────────────────────────────

    @app.route("/api/toggle_active_tool", methods=["PATCH"])
    def toggle_active_tool():
        """Swap active extruder between 0 (right) and 1 (left).

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("toggle_active_tool: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            tool = abs(p.printer_state.active_tool.value - 1)
            log.debug("toggle_active_tool: calling set_active_tool(%s)", tool)
            p.set_active_tool(tool)
            log.debug("toggle_active_tool: → ok")
            return _ok()
        except Exception as e:
            log.error("toggle_active_tool: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_tool_target_temp", methods=["PATCH"])
    def set_tool_target_temp():
        """Set nozzle temperature for a specific extruder (or the active tool).

        Body fields:
          printer  — printer name (required)
          temp     — target temperature in °C; use 0 to turn off
          extruder — (optional) 0=right nozzle, 1=left nozzle; defaults to active tool if absent

        Camera scripts must use this route (Tier 1) instead of send_gcode/M104 — a dedicated
        route exists for this operation; raw gcode is a Tier 2 escalation violation.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_tool_target_temp: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            target = int(_rargs().get("temp", 0))
            body = request.get_json(silent=True) or {}
            ext = body.get("extruder", p.printer_state.active_tool.value)
            log.debug("set_tool_target_temp: target=%s ext=%s", target, ext)
            p.set_nozzle_temp_target(target, ext)
            log.debug("set_tool_target_temp: → ok")
            return _ok()
        except Exception as e:
            log.error("set_tool_target_temp: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_bed_target_temp", methods=["PATCH"])
    def set_bed_target_temp():
        """Set heated bed temperature. ?temp=<°C>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_bed_target_temp: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            target = int(_rargs().get("temp", 0))
            log.debug("set_bed_target_temp: target=%s", target)
            p.set_bed_temp_target(target)
            log.debug("set_bed_target_temp: → ok")
            return _ok()
        except Exception as e:
            log.error("set_bed_target_temp: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_chamber_target_temp", methods=["PATCH"])
    def set_chamber_target_temp():
        """Set chamber temperature target. On H2D, sends MQTT; on A1/P1S, stores target for external chamber management. ?temp=<°C>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_chamber_target_temp: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            target = int(_rargs().get("temp", 0))
            log.debug("set_chamber_target_temp: target=%s", target)
            p.set_chamber_temp_target(target)
            log.debug("set_chamber_target_temp: → ok")
            return _ok()
        except Exception as e:
            log.error("set_chamber_target_temp: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── fans ───────────────────────────────────────────────────────────────────

    @app.route("/api/set_aux_fan_speed_target", methods=["PATCH"])
    def set_aux_fan_speed_target():
        """Set aux (recirculation) fan speed. ?percent=<0-100>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_aux_fan_speed_target: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            pct = int(_rargs().get("percent", 0))
            log.debug("set_aux_fan_speed_target: pct=%s", pct)
            p.set_aux_fan_speed_target_percent(pct)
            log.debug("set_aux_fan_speed_target: → ok")
            return _ok()
        except Exception as e:
            log.error("set_aux_fan_speed_target: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_exhaust_fan_speed_target", methods=["PATCH"])
    def set_exhaust_fan_speed_target():
        """Set exhaust fan speed. ?percent=<0-100>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_exhaust_fan_speed_target: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            pct = int(_rargs().get("percent", 0))
            log.debug("set_exhaust_fan_speed_target: pct=%s", pct)
            p.set_exhaust_fan_speed_target_percent(pct)
            log.debug("set_exhaust_fan_speed_target: → ok")
            return _ok()
        except Exception as e:
            log.error("set_exhaust_fan_speed_target: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_fan_speed_target", methods=["PATCH"])
    def set_fan_speed_target():
        """Set part-cooling fan speed. ?percent=<0-100>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_fan_speed_target: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            pct = int(_rargs().get("percent", 0))
            log.debug("set_fan_speed_target: pct=%s", pct)
            p.set_part_cooling_fan_speed_target_percent(pct)
            log.debug("set_fan_speed_target: → ok")
            return _ok()
        except Exception as e:
            log.error("set_fan_speed_target: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── light / speed ──────────────────────────────────────────────────────────

    @app.route("/api/set_light_state", methods=["PATCH"])
    def set_light_state():
        """Set chamber light. ?state=on|off

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_light_state: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            state = _rargs().get("state") == "on"
            log.debug("set_light_state: state=%s", state)
            p.light_state = state
            log.debug("set_light_state: → ok")
            return _ok()
        except Exception as e:
            log.error("set_light_state: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_speed_level", methods=["PATCH"])
    def set_speed_level():
        """Set print speed level. ?level=quiet|standard|sport|ludicrous

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_speed_level: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambutools import SpeedLevel
            level = _rargs().get("level", "standard")
            log.debug("set_speed_level: level=%s", level)
            p.speed_level = SpeedLevel[level.upper()]
            log.debug("set_speed_level: → ok")
            return _ok()
        except KeyError as exc:
            log.warning("set_speed_level: unknown speed level: %s", type(exc).__name__)
            return _err(f"Invalid level '{level}'. Must be one of: quiet, standard, sport, ludicrous.")
        except Exception as e:
            log.error("set_speed_level: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── filament ───────────────────────────────────────────────────────────────

    @app.route("/api/unload_filament", methods=["POST"])
    def unload_filament():
        """⚠️ Unload the currently loaded filament back to AMS. ?ams_id=<int>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        ams_id is the internal unit id (AMS 2 Pro from 0, AMS HT from 128); without it the
        unload names the unit, or external holder (254/255), the active tray is in, or 0 when none is. An unload the
        printer's reply refuses within 5 s answers 409 with the decoded reason (bpm's
        ``command_error`` entry in ``hms_errors``).
        """
        log.debug("unload_filament: called")
        p, name = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from tools.filament import _await_change_refusal, _default_unload_ams_id
            raw = _rargs().get("ams_id")
            ams_id = int(raw) if raw not in (None, "") else _default_unload_ams_id(p.printer_state)
            log.debug("unload_filament: calling printer.unload_filament(ams_id=%s)", ams_id)
            p.unload_filament(ams_id=ams_id)
            refusal = _await_change_refusal(name)
            if refusal:
                log.warning("unload_filament: printer refused ams_id=%s: %s", ams_id, refusal)
                return _err(f"printer refused the unload: {refusal}", HTTPStatus.CONFLICT)
            log.debug("unload_filament: → ok")
            return _ok()
        except Exception as e:
            log.error("unload_filament: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/load_filament", methods=["POST"])
    def load_filament():
        """⚠️ Load filament from an AMS slot. ?slot=<0-3>&ams_id=<int>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        ams_id is the internal unit id (AMS 2 Pro from 0, AMS HT from 128; default 0). A load
        the printer's reply refuses within 5 s (for example while the unit is drying) answers
        409 with the decoded reason (bpm's ``command_error`` entry in ``hms_errors``).
        """
        log.debug("load_filament: called")
        p, name = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from tools.filament import _await_change_refusal
            slot = int(_rargs().get("slot", 0))
            ams_id = int(_rargs().get("ams_id", 0))
            log.debug("load_filament: slot=%s ams_id=%s", slot, ams_id)
            p.load_filament(slot, ams_id=ams_id)
            refusal = _await_change_refusal(name)
            if refusal:
                log.warning("load_filament: printer refused ams_id=%s slot=%s: %s", ams_id, slot, refusal)
                return _err(f"printer refused the load: {refusal}", HTTPStatus.CONFLICT)
            log.debug("load_filament: → ok")
            return _ok()
        except Exception as e:
            log.error("load_filament: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/refresh_spool_rfid", methods=["POST"])
    def refresh_spool_rfid():
        """⚠️ Trigger RFID re-scan on an AMS slot. ?slot_id=<0-3>&ams_id=<0-n>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("refresh_spool_rfid: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            slot_id = int(_rargs().get("slot_id", 0))
            ams_id = int(_rargs().get("ams_id", 0))
            log.debug("refresh_spool_rfid: slot_id=%s ams_id=%s", slot_id, ams_id)
            p.refresh_spool_rfid(slot_id, ams_id=ams_id)
            log.debug("refresh_spool_rfid: → ok")
            return _ok()
        except Exception as e:
            log.error("refresh_spool_rfid: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_spool_details", methods=["PATCH"])
    def set_spool_details():
        """Update filament metadata for an AMS slot. ?tray_id=<int>&tray_info_idx=<str>&...

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_spool_details: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            tray_id = int(_rargs().get("tray_id", 0))
            tray_info_idx = _rargs().get("tray_info_idx", "")
            tray_id_name = _rargs().get("tray_id_name", "")
            tray_type = _rargs().get("tray_type", "")
            tray_color = _rargs().get("tray_color", "")
            nozzle_temp_min = int(_rargs().get("nozzle_temp_min", 0)) if "nozzle_temp_min" in _rargs() else -1
            nozzle_temp_max = int(_rargs().get("nozzle_temp_max", 0)) if "nozzle_temp_max" in _rargs() else -1
            log.debug("set_spool_details: tray_id=%s tray_info_idx=%s", tray_id, tray_info_idx)
            p.set_spool_details(tray_id, tray_info_idx, tray_id_name, tray_type, tray_color, nozzle_temp_min, nozzle_temp_max)
            log.debug("set_spool_details: → ok (sleeping 2s)")
            time.sleep(2)
            return _ok()
        except Exception as e:
            log.error("set_spool_details: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── print control ──────────────────────────────────────────────────────────

    @app.route("/api/resume_printing", methods=["POST"])
    def resume_printing():
        """⚠️ Resume a paused print job.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("resume_printing: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("resume_printing: calling printer.resume_printing()")
            p.resume_printing()
            log.debug("resume_printing: → ok")
            return _ok()
        except Exception as e:
            log.error("resume_printing: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/pause_printing", methods=["POST"])
    def pause_printing():
        """⚠️ Pause the current print job.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("pause_printing: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("pause_printing: calling printer.pause_printing()")
            p.pause_printing()
            log.debug("pause_printing: → ok")
            return _ok()
        except Exception as e:
            log.error("pause_printing: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/stop_printing", methods=["POST"])
    def stop_printing():
        """⚠️ Stop (cancel) the current print job.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("stop_printing: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("stop_printing: calling printer.stop_printing()")
            p.stop_printing()
            log.debug("stop_printing: → ok")
            return _ok()
        except Exception as e:
            log.error("stop_printing: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/clear_print_error", methods=["POST"])
    def clear_print_error():
        """⚠️ Clear an active print_error on the printer. ?print_error=<int>&subtask_id=<str>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        Sends two commands matching the protocol BambuStudio uses when dismissing an
        error dialog: clean_print_error (clears the error value) and a uiop signal
        (acknowledges the dialog). Without both commands, the printer may re-raise the
        error on the next push_status.

        ?print_error=0 clears any active error without specifying a code.
        """
        log.debug("clear_print_error: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            print_error = int(_rargs().get("print_error", 0))
            subtask_id = _rargs().get("subtask_id", "")
            log.debug("clear_print_error: print_error=%s subtask_id=%s", print_error, subtask_id)
            p.clean_print_error(subtask_id=subtask_id, print_error=print_error)
            p.clean_print_error_uiop(print_error=print_error)
            log.debug("clear_print_error: → ok print_error=%08X", print_error)
            return _ok()
        except Exception as e:
            log.error("clear_print_error: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/print_3mf", methods=["POST"])
    def print_3mf():
        """⚠️ Start printing a .3mf file from SD card. ?filename=&platenum=&plate=AUTO|COOL_PLATE|ENG_PLATE|HOT_PLATE|TEXTURED_PLATE&use_ams=true|false&ams_mapping=&bl=off|on|auto&flow=off|on|auto&nozzle_offset=off|on|auto&tl=true|false&plate_clear=camera|user

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        ⛔ BLOCKED during active prints (gcode_state RUNNING or PREPARE) — returns 409.
        ⛔ Returns 409 unless plate_clear says who found the plate clear: camera after a check_plate look
        that saw where the job prints, or user when a person looked.
        Returns 400 when bpm refuses the plate, for example use_ams=false on a dual-nozzle plate
        that carries no extruder map, and for a calibration value other than off, on or auto.
        """
        log.debug("print_3mf: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools._guards import check_active_print_guard
        blocked = check_active_print_guard(p, pname or "unknown", "print_3mf")
        if blocked:
            return _err(blocked["error"], code=HTTPStatus.CONFLICT)
        from tools import plate_check
        try:
            from bpm.bambutools import PlateType, parse_calibration_mode
            filename = _rargs().get("filename", "")
            platenum = int(_rargs().get("platenum", 0))
            plate_str = _rargs().get("plate", "AUTO").upper()
            platetype = PlateType[plate_str]
            use_ams = _rargs().get("use_ams") == "true"
            ams_mapping = _rargs().get("ams_mapping")
            bl = parse_calibration_mode(_rargs().get("bl") or "off")
            flow = parse_calibration_mode(_rargs().get("flow") or "off")
            nozzle_offset = parse_calibration_mode(_rargs().get("nozzle_offset") or "auto")
            tl = _rargs().get("tl") == "true"
            refused = plate_check._refusal(p, pname or "unknown", _rargs().get("plate_clear", ""),
                                          lambda: plate_check._job_box(p, pname or "unknown", filename, platenum))
            if refused:
                log.warning("print_3mf: refused: the plate was not checked")
                return _err(refused, code=HTTPStatus.CONFLICT)
            if ams_mapping:
                from tools.files import _ams_mapping_refusal
                refusal = _ams_mapping_refusal(ams_mapping)
                if refusal:
                    log.warning("print_3mf: refused: %s", refusal)
                    return _err(refusal, code=HTTPStatus.BAD_REQUEST)
            if use_ams and not ams_mapping:
                # Same resolution as the print_file MCP tool: the 3mf carries no
                # usable mapping, so build it from the loaded spools or refuse.
                from tools.files import _resolve_print_mapping
                res = _resolve_print_mapping(pname or "unknown", p, filename, platenum)
                if "error" in res:
                    log.warning("print_3mf: refused: %s", res["error"])
                    return _err(res["error"], code=HTTPStatus.BAD_REQUEST)
                ams_mapping = res["ams_mapping_json"]
            log.debug("print_3mf: filename=%s platenum=%s plate=%s use_ams=%s ams_mapping=%s", filename, platenum, platetype, use_ams, ams_mapping)
            p.print_3mf_file(filename, platenum, platetype, use_ams, ams_mapping=ams_mapping, bedlevel=bl, flow=flow, timelapse=tl, nozzle_offset=nozzle_offset)
            plate_check._forget(pname or "unknown")
            log.debug("print_3mf: → ok")
            return _ok()
        except ValueError as e:
            log.warning("print_3mf: refused: %s", e)
            return _err(str(e), code=HTTPStatus.BAD_REQUEST)
        except Exception as e:
            log.error("print_3mf: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/skip_objects", methods=["POST"])
    def skip_objects():
        """⚠️ Skip one or more objects. ?objects=<id1>,<id2>,...

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("skip_objects: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            objects = _rargs().get("objects", "").split(",")
            log.debug("skip_objects: objects=%s", objects)
            p.skip_objects(objects)
            log.debug("skip_objects: → ok")
            return _ok()
        except Exception as e:
            log.error("skip_objects: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── SD card ────────────────────────────────────────────────────────────────

    @app.route("/api/refresh_sdcard_3mf_files", methods=["POST"])
    def refresh_sdcard_3mf_files():
        """⚠️ Trigger refresh of .3mf file listing from SD card.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        Answers 502 ``{"status": "error", "reason": "SD card listing failed"}`` when the live
        FTPS listing failed, so a failed refresh is never reported as success. An empty card
        is a success.
        """
        log.debug("refresh_sdcard_3mf_files: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("refresh_sdcard_3mf_files: calling get_sdcard_3mf_files()")
            if p.get_sdcard_3mf_files() is None:
                log.warning("refresh_sdcard_3mf_files: SD card listing failed")
                return _err("SD card listing failed", code=HTTPStatus.BAD_GATEWAY)
            log.debug("refresh_sdcard_3mf_files: → ok")
            return _ok()
        except Exception as e:
            log.error("refresh_sdcard_3mf_files: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/get_sdcard_3mf_files")
    def get_sdcard_3mf_files():
        """Return list of .3mf files on SD card.

        ?cached=true returns the in-memory cached copy without a live FTPS fetch.
        Use when stale data is acceptable and low latency matters.
        Default (cached=false) performs a live FTPS fetch for up-to-date results, and answers
        502 ``{"status": "error", "reason": "SD card listing failed"}`` when that fetch failed
        (an empty card is a 200 with an empty tree). ``cached=true`` never fails: an empty
        cache is a JSON null.
        """
        log.debug("get_sdcard_3mf_files: called")
        args = _rargs()
        p, _ = _get_printer(args)
        if p is None:
            return _err("no printer")
        try:
            use_cache = str(args.get("cached", "false")).lower() == "true"
            if use_cache:
                log.debug("get_sdcard_3mf_files: returning cached_sd_card_3mf_files")
                result = p.cached_sd_card_3mf_files
            else:
                log.debug("get_sdcard_3mf_files: calling printer.get_sdcard_3mf_files()")
                result = p.get_sdcard_3mf_files()
                if result is None:
                    log.warning("get_sdcard_3mf_files: SD card listing failed")
                    return _err("SD card listing failed", code=HTTPStatus.BAD_GATEWAY)
            log.debug("get_sdcard_3mf_files: → ok")
            return jsonify(result)
        except Exception as e:
            log.error("get_sdcard_3mf_files: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/refresh_sdcard_contents", methods=["POST"])
    def refresh_sdcard_contents():
        """⚠️ Trigger full SD card contents refresh.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        Answers 502 ``{"status": "error", "reason": "SD card listing failed"}`` when the live
        FTPS listing failed, so a failed refresh is never reported as success. An empty card
        is a success.
        """
        log.debug("refresh_sdcard_contents: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("refresh_sdcard_contents: calling get_sdcard_contents()")
            if p.get_sdcard_contents() is None:
                log.warning("refresh_sdcard_contents: SD card listing failed")
                return _err("SD card listing failed", code=HTTPStatus.BAD_GATEWAY)
            log.debug("refresh_sdcard_contents: → ok")
            return _ok()
        except Exception as e:
            log.error("refresh_sdcard_contents: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/get_sdcard_contents")
    def get_sdcard_contents():
        """Return full SD card directory listing.

        ?cached=true returns the in-memory cached copy without a live FTPS fetch.
        Use when stale data is acceptable and low latency matters.
        Default (cached=false) performs a live FTPS fetch for up-to-date results, and answers
        502 ``{"status": "error", "reason": "SD card listing failed"}`` when that fetch failed
        (an empty card is a 200 with an empty tree). ``cached=true`` never fails: an empty
        cache is a JSON null.
        """
        log.debug("get_sdcard_contents: called")
        args = _rargs()
        p, _ = _get_printer(args)
        if p is None:
            return _err("no printer")
        try:
            use_cache = str(args.get("cached", "false")).lower() == "true"
            if use_cache:
                log.debug("get_sdcard_contents: returning cached_sd_card_contents")
                result = p.cached_sd_card_contents
            else:
                log.debug("get_sdcard_contents: calling printer.get_sdcard_contents()")
                result = p.get_sdcard_contents()
                if result is None:
                    log.warning("get_sdcard_contents: SD card listing failed")
                    return _err("SD card listing failed", code=HTTPStatus.BAD_GATEWAY)
            log.debug("get_sdcard_contents: → ok")
            return jsonify(result)
        except Exception as e:
            log.error("get_sdcard_contents: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/find_3mf_by_name")
    def find_3mf_by_name():
        """Search SD card 3MF file tree by filename. ?name=<filename>"""
        log.debug("find_3mf_by_name: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            target_name = _rargs().get("name", "")
            log.debug("find_3mf_by_name: target_name=%s", target_name)
            if not target_name:
                return _err("name parameter required")
            from bpm.bambuproject import get_3mf_entry_by_name as _bpm_search
            tree = p.get_sdcard_3mf_files()
            if tree is None:
                return _err("SD card listing failed", code=HTTPStatus.BAD_GATEWAY)
            result = _bpm_search(tree, target_name)
            log.debug("find_3mf_by_name: → %s", "found" if result else "not found")
            return jsonify({"entry": result} if result else {"error": f"Not found: {target_name}"})
        except Exception as e:
            log.error("find_3mf_by_name: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/find_3mf_by_id")
    def find_3mf_by_id():
        """Search SD card 3MF file tree by full path ID. ?id=<path>"""
        log.debug("find_3mf_by_id: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            target_id = _rargs().get("id", "")
            log.debug("find_3mf_by_id: target_id=%s", target_id)
            if not target_id:
                return _err("id parameter required")
            from bpm.bambuproject import get_3mf_entry_by_id as _bpm_search
            tree = p.get_sdcard_3mf_files()
            if tree is None:
                return _err("SD card listing failed", code=HTTPStatus.BAD_GATEWAY)
            result = _bpm_search(tree, target_id)
            log.debug("find_3mf_by_id: → %s", "found" if result else "not found")
            return jsonify({"entry": result} if result else {"error": f"Not found: {target_id}"})
        except Exception as e:
            log.error("find_3mf_by_id: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/delete_sdcard_file", methods=["DELETE"])
    def delete_sdcard_file():
        """⚠️ Delete a file or folder from SD card. ?file=<path> (trailing / for folder)

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("delete_sdcard_file: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            path = _rargs().get("file", "")
            log.debug("delete_sdcard_file: path=%s", path)
            if path.endswith("/"):
                result = p.delete_sdcard_folder(path)
            else:
                result = p.delete_sdcard_file(path)
            log.debug("delete_sdcard_file: → ok")
            return jsonify(result)
        except Exception as e:
            log.error("delete_sdcard_file: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/make_sdcard_directory", methods=["POST"])
    def make_sdcard_directory():
        """⚠️ Create a directory on SD card. ?dir=<path>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("make_sdcard_directory: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            d = _rargs().get("dir", "")
            log.debug("make_sdcard_directory: dir=%s", d)
            result = p.make_sdcard_directory(d)
            log.debug("make_sdcard_directory: → ok")
            return jsonify(result)
        except Exception as e:
            log.error("make_sdcard_directory: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/rename_sdcard_file", methods=["PATCH"])
    def rename_sdcard_file():
        """Rename or move an SD card file. ?src=<path>&dest=<path>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("rename_sdcard_file: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            src = _rargs().get("src", "")
            dest = _rargs().get("dest", "")
            log.debug("rename_sdcard_file: src=%s dest=%s", src, dest)
            result = p.rename_sdcard_file(src, dest)
            log.debug("rename_sdcard_file: → ok")
            return jsonify(result)
        except Exception as e:
            log.error("rename_sdcard_file: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/upload_file_to_host", methods=["GET", "POST"])
    def upload_file_to_host():
        """Upload a file to the local uploads directory. POST multipart/form-data with field 'myFile'."""
        log.debug("upload_file_to_host: called")
        try:
            f = request.files.get("myFile")
            if f is None:
                return _err("no file in request", HTTPStatus.BAD_REQUEST)
            dest = _safe_upload_path(f.filename or "")
            if dest is None:
                return _err("invalid filename", HTTPStatus.BAD_REQUEST)
            log.debug("upload_file_to_host: saving to %s", dest)
            f.save(str(dest))
            log.debug("upload_file_to_host: → ok")
            return _ok(filename=dest.name)
        except Exception as e:
            log.error("upload_file_to_host: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/upload_file_to_printer", methods=["POST"])
    def upload_file_to_printer():
        """⚠️ Upload a local file to the printer SD card. ?src=<filename_in_uploads>&dest=<remote_path>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("upload_file_to_printer: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            src = _rargs().get("src", "")
            dest = _rargs().get("dest", "")
            local = _safe_upload_path(src)
            if local is None:
                return _err("invalid src filename", HTTPStatus.BAD_REQUEST)
            log.debug("upload_file_to_printer: src=%s dest=%s", local, dest)
            result = p.upload_sdcard_file(str(local), dest)
            log.debug("upload_file_to_printer: → ok")
            return jsonify(result)
        except Exception as e:
            log.error("upload_file_to_printer: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/download_file_from_printer", methods=["GET", "POST"])
    def download_file_from_printer():
        """⚠️ Download a file from the printer SD card and return it. ?src=<remote_path>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("download_file_from_printer: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            src = _rargs().get("src", "")
            filename = src[src.rindex("/") + 1:]
            local = _safe_upload_path(filename)
            if local is None:
                return _err("invalid src filename", HTTPStatus.BAD_REQUEST)
            log.debug("download_file_from_printer: src=%s local=%s", src, local)
            p.download_sdcard_file(src, str(local))
            log.debug("download_file_from_printer: → serving %s", local.name)
            return send_from_directory(_UPLOADS, local.name)
        except Exception as e:
            log.error("download_file_from_printer: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── detectors ─────────────────────────────────────────────────────────────

    @app.route("/api/set_buildplate_marker_detector", methods=["PATCH"])
    def set_buildplate_marker_detector():
        """Enable/disable buildplate ArUco marker detector. ?enabled=true|false

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_buildplate_marker_detector: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            enabled = _rargs().get("enabled") == "true"
            log.debug("set_buildplate_marker_detector: enabled=%s", enabled)
            p.set_buildplate_marker_detector(enabled)
            log.debug("set_buildplate_marker_detector: → ok")
            return _ok()
        except Exception as e:
            log.error("set_buildplate_marker_detector: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_first_layer_inspection", methods=["PATCH"])
    def set_first_layer_inspection():
        """Enable/disable first-layer LiDAR/camera inspection. ?enabled=true|false

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_first_layer_inspection: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            enabled = _rargs().get("enabled") == "true"
            log.debug("set_first_layer_inspection: enabled=%s", enabled)
            cmd = {
                "xcam": {
                    "command": "xcam_control_set",
                    "control": enabled,
                    "enable": enabled,
                    "module_name": "first_layer_inspector",
                    "print_halt": False,
                    "sequence_id": "0",
                }
            }
            p.send_anything(json.dumps(cmd))
            log.debug("set_first_layer_inspection: → ok")
            return _ok()
        except Exception as e:
            log.error("set_first_layer_inspection: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_spaghetti_detector", methods=["PATCH"])
    def set_spaghetti_detector():
        """Enable/disable spaghetti detector. ?enabled=true|false&sensitivity=low|medium|high

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_spaghetti_detector: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            enabled = _rargs().get("enabled") == "true"
            sensitivity = _rargs().get("sensitivity", "medium")
            log.debug("set_spaghetti_detector: enabled=%s sensitivity=%s", enabled, sensitivity)
            p.set_spaghetti_detector(enabled, sensitivity)
            log.debug("set_spaghetti_detector: → ok")
            return _ok()
        except Exception as e:
            log.error("set_spaghetti_detector: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_purgechutepileup_detector", methods=["PATCH"])
    def set_purgechutepileup_detector():
        """Enable/disable purge chute pile-up detector. ?enabled=true|false&sensitivity=low|medium|high

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_purgechutepileup_detector: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            enabled = _rargs().get("enabled") == "true"
            sensitivity = _rargs().get("sensitivity", "medium")
            log.debug("set_purgechutepileup_detector: enabled=%s sensitivity=%s", enabled, sensitivity)
            p.set_purgechutepileup_detector(enabled, sensitivity)
            log.debug("set_purgechutepileup_detector: → ok")
            return _ok()
        except Exception as e:
            log.error("set_purgechutepileup_detector: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_nozzleclumping_detector", methods=["PATCH"])
    def set_nozzleclumping_detector():
        """Enable/disable nozzle clumping detector. ?enabled=true|false&sensitivity=low|medium|high

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_nozzleclumping_detector: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            enabled = _rargs().get("enabled") == "true"
            sensitivity = _rargs().get("sensitivity", "medium")
            log.debug("set_nozzleclumping_detector: enabled=%s sensitivity=%s", enabled, sensitivity)
            p.set_nozzleclumping_detector(enabled, sensitivity)
            log.debug("set_nozzleclumping_detector: → ok")
            return _ok()
        except Exception as e:
            log.error("set_nozzleclumping_detector: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_airprinting_detector", methods=["PATCH"])
    def set_airprinting_detector():
        """Enable/disable air-printing detector. ?enabled=true|false&sensitivity=low|medium|high

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_airprinting_detector: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            enabled = _rargs().get("enabled") == "true"
            sensitivity = _rargs().get("sensitivity", "medium")
            log.debug("set_airprinting_detector: enabled=%s sensitivity=%s", enabled, sensitivity)
            p.set_airprinting_detector(enabled, sensitivity)
            log.debug("set_airprinting_detector: → ok")
            return _ok()
        except Exception as e:
            log.error("set_airprinting_detector: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/get_detector_settings")
    def get_detector_settings():
        """Return the current state of all X-Cam AI detector settings on the printer.

        Returns enabled/disabled state and sensitivity for each supported detector:
        spaghetti_detector, buildplate_marker_detector, airprinting_detector,
        purgechutepileup_detector, nozzleclumping_detector. Also returns the legacy
        home_flag detectors: nozzle_blob_detect and air_print_detect.
        Each entry includes 'supported' (bool) indicating hardware support.
        """
        log.debug("get_detector_settings: called")
        p, name = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from session_manager import session_manager
            config = session_manager.get_config(name)
            if config is None:
                return _err(f"Printer '{name}' config unavailable")
            log.debug("get_detector_settings: building detector state for %s", name)
            result = {
                "spaghetti_detector": {
                    "enabled": config.spaghetti_detector,
                    "sensitivity": config.spaghetti_detector_sensitivity,
                    "supported": config.capabilities.has_spaghetti_detector_support,
                },
                "buildplate_marker_detector": {
                    "enabled": config.buildplate_marker_detector,
                    "supported": config.capabilities.has_buildplate_marker_detector_support,
                },
                "airprinting_detector": {
                    "enabled": config.airprinting_detector,
                    "sensitivity": config.airprinting_detector_sensitivity,
                    "supported": config.capabilities.has_airprinting_detector_support,
                },
                "purgechutepileup_detector": {
                    "enabled": config.purgechutepileup_detector,
                    "sensitivity": config.purgechutepileup_detector_sensitivity,
                    "supported": config.capabilities.has_purgechutepileup_detector_support,
                },
                "nozzleclumping_detector": {
                    "enabled": config.nozzleclumping_detector,
                    "sensitivity": config.nozzleclumping_detector_sensitivity,
                    "supported": config.capabilities.has_nozzleclumping_detector_support,
                },
                "nozzle_blob_detect": {
                    "enabled": config.nozzle_blob_detect,
                    "supported": config.capabilities.has_nozzle_blob_detect_support,
                },
                "air_print_detect": {
                    "enabled": config.air_print_detect,
                    "supported": config.capabilities.has_air_print_detect_support,
                },
            }
            log.debug("get_detector_settings: → ok %d detectors", len(result))
            return jsonify(result)
        except Exception as e:
            log.error("get_detector_settings: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── print options / gcode / AMS ───────────────────────────────────────────

    @app.route("/api/set_print_option", methods=["PATCH"])
    def set_print_option():
        """Set a print option flag. ?option=AUTO_RECOVERY|SOUND_ENABLE|...&enabled=true|false

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_print_option: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambutools import PrintOption
            option = PrintOption[_rargs().get("option", "").upper()]
            enabled = _rargs().get("enabled") == "true"
            log.debug("set_print_option: option=%s enabled=%s", option, enabled)
            p.set_print_option(option, enabled)
            log.debug("set_print_option: → ok")
            return _ok()
        except Exception as e:
            log.error("set_print_option: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/send_gcode", methods=["POST"])
    def send_gcode():
        """⚠️ Send raw G-code commands. ?gcode=<commands> (use | as newline separator)

        Camera script escalation tier: Tier 2 — ONLY valid when no dedicated API route covers
        the operation. Legitimate uses: G28 (home), G0/G1 (motion), G90/G91 (mode), M400 (wait).
        NOT valid for temperature: use PATCH /api/set_tool_target_temp instead (M104 via send_gcode
        is a Tier 1 violation when a dedicated temperature route exists).

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        ⛔ BLOCKED during active prints (gcode_state RUNNING or PREPARE) — returns 409.
        """
        log.debug("send_gcode: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools._guards import check_active_print_guard
        blocked = check_active_print_guard(p, pname or "unknown", "send_gcode")
        if blocked:
            return _err(blocked["error"], code=HTTPStatus.CONFLICT)
        try:
            gcode = _rargs().get("gcode", "").replace("|", "\n")
            log.debug("send_gcode: gcode=%s", repr(gcode[:80]))
            p.send_gcode(gcode)
            log.debug("send_gcode: → ok")
            return _ok()
        except Exception as e:
            log.error("send_gcode: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/send_mqtt_command", methods=["POST"])
    def send_mqtt_command():
        """⚠️ Send a raw MQTT command JSON to the printer's request topic. ?command_json=<json>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        ⚠️ LAST-RESORT TOOL. Bypasses all safety checks. Incorrect commands can damage
        prints, trigger hardware faults, or put the printer into an unrecoverable state.
        command_json must be a valid JSON string matching the Bambu Lab MQTT command schema.
        """
        log.debug("send_mqtt_command: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            import json as _json
            command_json = _rargs().get("command_json", "")
            _json.loads(command_json)  # validate JSON before sending
            log.debug("send_mqtt_command: command=%s", command_json[:80])
            p.send_anything(command_json)
            log.debug("send_mqtt_command: → ok")
            return _ok()
        except ValueError as e:
            log.error("send_mqtt_command: invalid JSON: %s", e)
            return _err(f"invalid JSON: {e}")
        except Exception as e:
            log.error("send_mqtt_command: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/send_ams_control_command", methods=["POST"])
    def send_ams_control_command():
        """⚠️ Send AMS control command. ?cmd=PAUSE|RESUME|RESET|DONE|ABORT&resume_print=true|false

        DONE answers a load prompt's "Filament Extruded, Continue"; ABORT cancels the running
        filament load or unload. RESUME also resumes the print unless resume_print=false.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("send_ams_control_command: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambutools import AMSControlCommand
            cmd = AMSControlCommand[_rargs().get("cmd", "").upper()]
            log.debug("send_ams_control_command: cmd=%s", cmd)
            resume_print = str(_rargs().get("resume_print", "true")).lower() != "false"
            p.send_ams_control_command(cmd, resume_print=resume_print)
            log.debug("send_ams_control_command: → ok")
            return _ok()
        except Exception as e:
            log.error("send_ams_control_command: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/set_ams_user_setting", methods=["PATCH"])
    def set_ams_user_setting():
        """Set AMS user setting. ?setting=CALIBRATE_REMAIN_FLAG|STARTUP_READ_OPTION|TRAY_READ_OPTION&enabled=true|false

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_ams_user_setting: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambutools import AMSUserSetting
            setting = AMSUserSetting[_rargs().get("setting", "").upper()]
            enabled = _rargs().get("enabled") == "true"
            log.debug("set_ams_user_setting: setting=%s enabled=%s", setting, enabled)
            p.set_ams_user_setting(setting, enabled)
            log.debug("set_ams_user_setting: → ok")
            return _ok()
        except Exception as e:
            log.error("set_ams_user_setting: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/extrusion_calibrations")
    def extrusion_calibrations():
        """Read the printer's saved pressure advance (K) table and the row each tray uses.

        Read-only: sends the fixed extrusion_cali_get query and returns the reply. A missing
        reply is an error, never an empty table.
        """
        log.debug("extrusion_calibrations: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools.filament import get_extrusion_calibrations
        return _tool_json(get_extrusion_calibrations(pname))

    @app.route("/api/select_extrusion_calibration", methods=["POST"])
    def select_extrusion_calibration():
        """⚠️ Select an extrusion calibration profile for a filament slot. ?tray_id=<int>&cali_idx=<int>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        tray_id encoding: ams_id × 4 + slot (0–3), or ams_id (128 and up) for AMS HT. External spool: 254 (single-nozzle printer, or the left holder of a dual-nozzle printer) or 255 (right holder).
        cali_idx = -1 to auto-select the best matching profile for the loaded filament.
        """
        log.debug("select_extrusion_calibration: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            tray_id = int(_rargs().get("tray_id", 0))
            cali_idx = int(_rargs().get("cali_idx", -1))
            log.debug("select_extrusion_calibration: tray_id=%s cali_idx=%s", tray_id, cali_idx)
            p.select_extrusion_calibration_profile(tray_id, cali_idx)
            log.debug("select_extrusion_calibration: → ok")
            return _ok()
        except Exception as e:
            log.error("select_extrusion_calibration: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/turn_on_ams_dryer", methods=["POST"])
    def turn_on_ams_dryer():
        """⚠️ Start the AMS filament dryer. ?ams_id=<int>&target_temp=<int>&duration_hours=<int>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        ams_id is the internal chip_id (not the user-facing unit_id): AMS 2 Pro starts at 0,
        AMS HT starts at 128. target_temp defaults to 55°C; duration_hours defaults to 4.
        Only an AMS 2 Pro (45–65°C) or AMS HT (45–85°C) is sent the command, for 1–999 hours
        (no 24 h cap); anything else is refused with 400 before anything is published, as is a
        start while the AMS reports a reason it cannot dry (bpm ``dryer.refusal_message``, e.g.
        filament left in the AMS outlet). A start the printer's reply refuses answers 409 with
        the decoded reason (bpm ``dryer.fail_message``/``dryer.fail_code``).
        Success needs the unit to report DRYING within 10 s; a unit that was already DRYING and
        never reports anything else answers success with ``confirmed: false``.
        """
        log.debug("turn_on_ams_dryer: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from tools.filament import _await_dryer_start, _dryer_refused_reply, _dryer_request_error
            ams_id = int(_rargs().get("ams_id", 0))
            target_temp = int(_rargs().get("target_temp", 55))
            duration_hours = int(_rargs().get("duration_hours", 4))
            log.debug("turn_on_ams_dryer: ams_id=%s target_temp=%s duration_hours=%s", ams_id, target_temp, duration_hours)
            state = p.printer_state
            unit_before = next((u for u in (state.ams_units or []) if u.ams_id == ams_id), None) if state else None
            if unit_before is None:
                return _err(f"no AMS unit with ams_id {ams_id}", HTTPStatus.BAD_REQUEST)
            refusal = _dryer_request_error(unit_before, target_temp, duration_hours)
            if refusal:
                return _err(refusal, HTTPStatus.BAD_REQUEST)
            # dryer.state still holds the pre-command value until the next AMS info frame, so
            # snapshot it before publishing and let the shared poll ignore reads equal to it.
            heater_before = int(unit_before.dryer.state)
            fail_count_before = unit_before.dryer.fail_count
            p.turn_on_ams_dryer(target_temp=target_temp, duration=duration_hours, ams_id=ams_id)
            log.debug("turn_on_ams_dryer: command sent, polling for confirmation")

            def _unit():
                current = p.printer_state
                if not (current and current.ams_units):
                    return None
                return next((u for u in current.ams_units if u.ams_id == ams_id), None)

            outcome, unit = _await_dryer_start(_unit, heater_before, fail_count_before=fail_count_before)
            if outcome == "refused":
                reason = _dryer_refused_reply(unit)
                log.warning("turn_on_ams_dryer: printer refused ams_id=%s: %s", ams_id, reason)
                return _err(f"printer refused the dryer start: {reason}", HTTPStatus.CONFLICT)
            if outcome == "drying":
                return _ok(ams_id=ams_id, heater_state="DRYING", target_temp=target_temp, duration_hours=duration_hours)
            if outcome == "unconfirmed":
                return _ok(ams_id=ams_id, heater_state="DRYING", target_temp=target_temp, duration_hours=duration_hours, confirmed=False)
            final_state = unit.dryer.state.name if unit else "unknown"
            log.warning("turn_on_ams_dryer: heater_state did not reach DRYING within 10s (final: %s)", final_state)
            return _err(f"dryer command sent but heater_state did not reach DRYING within 10s (final: {final_state})")
        except Exception as e:
            log.error("turn_on_ams_dryer: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/turn_off_ams_dryer", methods=["POST"])
    def turn_off_ams_dryer():
        """⚠️ Stop the AMS filament dryer. ?ams_id=<int>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.

        ams_id is the internal chip_id: AMS 2 Pro starts at 0, AMS HT starts at 128. An unknown
        ams_id or a unit without a dryer is refused with 400 before anything is published.
        """
        log.debug("turn_off_ams_dryer: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            ams_id = int(_rargs().get("ams_id", 0))
            log.debug("turn_off_ams_dryer: ams_id=%s", ams_id)
            p.turn_off_ams_dryer(ams_id=ams_id)
            log.debug("turn_off_ams_dryer: → ok")
            return _ok()
        except ValueError as e:
            # bpm refuses an unknown ams_id or a unit without a dryer before it publishes
            log.warning("turn_off_ams_dryer: refused: %s", e)
            return _err(str(e), HTTPStatus.BAD_REQUEST)
        except Exception as e:
            log.error("turn_off_ams_dryer: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── nozzle ─────────────────────────────────────────────────────────────────

    @app.route("/api/set_nozzle_details", methods=["PATCH"])
    def set_nozzle_details():
        """Set nozzle diameter and type. ?nozzle_diameter=0.2|0.4|0.6|0.8&nozzle_type=BRASS|HARDENED_STEEL|...

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("set_nozzle_details: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambutools import NozzleDiameter, NozzleType
            nozzle_diameter = NozzleDiameter(float(_rargs().get("nozzle_diameter", 0.4)))
            nozzle_type = NozzleType[_rargs().get("nozzle_type", "BRASS")]
            log.debug("set_nozzle_details: diameter=%s type=%s", nozzle_diameter, nozzle_type)
            p.set_nozzle_details(nozzle_diameter, nozzle_type)
            log.debug("set_nozzle_details: → ok (sleeping 1s)")
            time.sleep(1)
            return _ok()
        except Exception as e:
            log.error("set_nozzle_details: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/refresh_nozzles", methods=["POST"])
    def refresh_nozzles():
        """⚠️ Trigger nozzle hardware re-read.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("refresh_nozzles: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("refresh_nozzles: calling printer.refresh_nozzles()")
            p.refresh_nozzles()
            log.debug("refresh_nozzles: → ok")
            return _ok()
        except Exception as e:
            log.error("refresh_nozzles: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── 3MF project info ───────────────────────────────────────────────────────

    @app.route("/api/get_3mf_props_for_file")
    def get_3mf_props_for_file():
        """Return 3MF project properties for a file on SD card. ?file=<path>&plate=<int>"""
        log.debug("get_3mf_props_for_file: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambuproject import get_project_info as _gpi
            file = _rargs().get("file", "")
            plate = int(_rargs().get("plate", 1))
            log.debug("get_3mf_props_for_file: file=%s plate=%s", file, plate)
            props = _gpi(file, p, plate_num=plate, use_cached_list=True)
            if not props:
                log.warning("get_3mf_props_for_file: not found file=%s", file)
                return _err("No file found", HTTPStatus.NOT_FOUND)
            log.debug("get_3mf_props_for_file: → ok")
            return jsonify(asdict(props))
        except Exception as e:
            log.error("get_3mf_props_for_file: error: %s", e, exc_info=True)
            return _err(str(e))

    def _tool_json(result):
        """Return an MCP tool's result as JSON, mapping its {"error": ...} shape to an error.

        A missing file, plate or image is 404; any other tool error is 500.
        """
        if isinstance(result, dict) and "error" in result:
            msg = str(result["error"])
            missing = msg.startswith(("File not found", "Could not retrieve", "No "))
            return _err(msg, HTTPStatus.NOT_FOUND if missing else HTTPStatus.INTERNAL_SERVER_ERROR)
        return jsonify(result)

    @app.route("/api/get_all_3mf_props_for_file")
    def get_all_3mf_props_for_file():
        """Return 3MF project properties for every plate of a file on SD card. ?file=<path>

        Same data as /api/get_3mf_props_for_file, one entry per plate, in one call. Plate
        thumbnail and top-view images are left out unless include_images=true.
        """
        log.debug("get_all_3mf_props_for_file: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools.files import get_all_project_info
        file = _rargs().get("file")
        include_images = _rargs().get("include_images", "false") == "true"
        return _tool_json(get_all_project_info(pname, file, include_images=include_images))

    @app.route("/api/get_file_info")
    def get_file_info_route():
        """Return the SD card listing entry for one file or folder. ?file=<path>"""
        log.debug("get_file_info_route: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools.files import get_file_info
        return _tool_json(get_file_info(pname, _rargs().get("file")))

    def _plate_image(pname, file, plate, quality, image_key):
        """Serve a plate image of a .3mf on SD card as image/jpeg."""
        import base64
        from tools.files import _get_plate_image
        result = _get_plate_image(pname, file, plate, quality, image_key=image_key)
        if "error" in result:
            return _tool_json(result)
        jpeg = base64.b64decode(result["data_uri"].split(",", 1)[1])
        return Response(jpeg, mimetype="image/jpeg")

    @app.route("/api/plate_thumbnail")
    def plate_thumbnail():
        """Return a plate's slicer thumbnail from a .3mf on SD card as a JPEG image. ?file=<path>&plate=<int>&quality=preview|standard|full"""
        log.debug("plate_thumbnail: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        return _plate_image(pname, _rargs().get("file"), int(_rargs().get("plate", 1)),
                            _rargs().get("quality", "standard"), "thumbnail")

    @app.route("/api/plate_topview")
    def plate_topview():
        """Return a plate's top-down layout image from a .3mf on SD card as a JPEG image. ?file=<path>&plate=<int>&quality=preview|standard|full"""
        log.debug("plate_topview: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        return _plate_image(pname, _rargs().get("file"), int(_rargs().get("plate", 1)),
                            _rargs().get("quality", "standard"), "topimg")

    @app.route("/api/preview_ams_mapping")
    def preview_ams_mapping_route():
        """Resolve, without printing, the ams_mapping print_3mf would send. ?file=<path>&plate=<int>

        Uses the spools the printer last reported, as print_3mf does when use_ams=true and no
        ams_mapping is given. A payload that carries an "error" key is still a preview: it is
        the reason print_3mf would refuse that plate.
        """
        log.debug("preview_ams_mapping_route: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools.files import _resolve_print_mapping
        file = _rargs().get("file")
        plate = int(_rargs().get("plate", 1))
        return jsonify(_resolve_print_mapping(pname, p, file, plate))

    @app.route("/api/get_current_3mf_props")
    def get_current_3mf_props():
        """Return 3MF project properties for the currently active print job."""
        log.debug("get_current_3mf_props: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            info = p.active_job_info
            if not info or not getattr(info, "project_info", None) or getattr(info.project_info, "id", "") == "":
                log.warning("get_current_3mf_props: no active job")
                return _err("No Job Found", HTTPStatus.NOT_FOUND)
            resp = asdict(info.project_info)
            resp["status"] = "success"
            log.debug("get_current_3mf_props: → ok")
            return jsonify(resp)
        except Exception as e:
            log.error("get_current_3mf_props: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── session / system ───────────────────────────────────────────────────────

    @app.route("/api/rename_printer", methods=["PATCH"])
    def rename_printer():
        """Rename the printer on its own firmware. ?new_name=<name>

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("rename_printer: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            new_name = _rargs().get("new_name", "").strip()
            if not new_name:
                return _err("new_name is required")
            log.debug("rename_printer: new_name=%s", new_name)
            p.rename_printer(new_name)
            log.debug("rename_printer: → ok")
            return _ok()
        except Exception as e:
            log.error("rename_printer: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/trigger_printer_refresh", methods=["POST"])
    def trigger_printer_refresh():
        """⚠️ Force printer to re-broadcast its full state.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("trigger_printer_refresh: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            log.debug("trigger_printer_refresh: calling printer.refresh()")
            p.refresh()
            log.debug("trigger_printer_refresh: → ok")
            return _ok()
        except Exception as e:
            log.error("trigger_printer_refresh: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/session_status")
    def session_status():
        """Return the MQTT session state and connectivity for a printer."""
        log.debug("session_status: called")
        p, pname = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        from tools.system import get_session_status
        return _tool_json(get_session_status(pname))

    @app.route("/api/toggle_session", methods=["PATCH"])
    def toggle_session():
        """Pause or resume the MQTT session for the printer.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("toggle_session: called")
        p, _ = _get_printer(_rargs())
        if p is None:
            return _err("no printer")
        try:
            from bpm.bambutools import ServiceState
            log.debug("toggle_session: service_state=%s", p.service_state)
            if p.service_state is ServiceState.PAUSED:
                p.resume_session()
            elif p.service_state is ServiceState.CONNECTED:
                p.pause_session()
            log.debug("toggle_session: → ok state=%s", p.service_state.name)
            return _ok(state=p.service_state.name)
        except Exception as e:
            log.error("toggle_session: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/dump_log")
    def dump_log():
        """Return the bambu-mcp server log."""
        log.debug("dump_log: called")
        try:
            log_path = os.environ.get("BAMBU_MCP_LOG_FILE") or os.path.join(os.path.dirname(__file__), "bambu-mcp.log")
            if not os.path.isfile(log_path):
                return Response("", mimetype="text/plain")
            with open(log_path, "r") as f:
                content = f.read()
            log.debug("dump_log: → %d bytes", len(content))
            return Response(content, mimetype="text/plain")
        except Exception as e:
            log.error("dump_log: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/truncate_log", methods=["DELETE"])
    def truncate_log():
        """⚠️ Truncate the bambu-mcp server log.

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        """
        log.debug("truncate_log: called")
        try:
            log_path = os.environ.get("BAMBU_MCP_LOG_FILE") or os.path.join(os.path.dirname(__file__), "bambu-mcp.log")
            if os.path.isfile(log_path):
                with open(log_path, "r+") as f:
                    os.ftruncate(f.fileno(), 0)
            log.debug("truncate_log: → ok")
            return _ok()
        except Exception as e:
            log.error("truncate_log: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/log_level")
    def get_log_level():
        """Return the server's own log level name."""
        return _ok(level=logs.level())

    @app.route("/api/set_log_level", methods=["POST"])
    def set_log_level_route():
        """Change the runtime log level.

        Query params: level=DEBUG|INFO|WARNING, the server's own level. It can
                       never hide a warning or an error.
                       bpm_level=DEBUG|INFO|WARNING|ERROR|CRITICAL (optional,
                       sets the bpm library's logger on its own)
        """
        level = request.args.get("level", "").upper()
        if not level:
            return _err("level parameter required"), 400
        if _log_level_setter is None:
            return _err("log level setter not registered"), 503
        bpm_level = request.args.get("bpm_level", "").upper() or None
        try:
            new_level = _log_level_setter(level, bpm_level)
            return _ok(level=new_level, bpm_level=bpm_level)
        except ValueError as e:
            return _err(str(e)), 400

    @app.route("/api/set_bpm_verbose", methods=["POST"])
    def set_bpm_verbose_route():
        """Toggle raw MQTT payload logging for a live printer session, no restart.

        Flips BambuConfig.verbose directly on the running session's config
        object (a plain mutable field bpm reads fresh on every _on_message
        call) — distinct from the bpm logger's level, which set_log_level's
        bpm_level already covers live. The bpm logger boots at ERROR and
        every session at verbose=False. Resets to that boot default on the
        next daemon restart (in-memory only).

        Query params: printer=<name> (optional, falls back to default)
                      verbose=true|false
        """
        p, name = _get_printer(request.args)
        if p is None:
            return _err("no connected printer"), 404
        verbose_arg = request.args.get("verbose", "")
        if verbose_arg.lower() not in ("true", "false"):
            return _err("verbose parameter must be true or false"), 400
        verbose = verbose_arg.lower() == "true"
        p.config.verbose = verbose
        log.warning("set_bpm_verbose: %s verbose=%s (live, no restart)", name, verbose)
        return _ok(printer=name, verbose=verbose)

    # ── server info ───────────────────────────────────────────────────────────

    @app.route("/api/server_info")
    def server_info():
        """
        Return runtime port pool state for the bambu-mcp server.

        No printer parameter required — this is server-level state.

        Returns:
            api_port       — TCP port the REST API is currently bound to
            api_url        — convenience base URL: http://localhost:{api_port}/api
            pool_start     — first port in the shared ephemeral pool (default 49152)
            pool_end       — last port in the shared ephemeral pool inclusive (default 49351)
            pool_size      — total number of ports in the pool
            pool_available — number of unclaimed ports remaining
            pool_claimed   — sorted list of all currently claimed port numbers (API + camera stream servers and relays)
            stream_count   — number of active camera stream servers
            streams        — {printer_name: {port, url}} for each active stream
        """
        log.debug("server_info: called")
        try:
            from port_pool import port_pool as _pp
            from camera.mjpeg_server import mjpeg_server as _mjs
            state = _pp.get_state()
            streams = _mjs.get_active_streams()
            pool_size = state["pool_end"] - state["pool_start"] + 1
            result = {
                "api_port":       _port,
                "api_url":        public_url.base(_port) + "/api",
                "pool_start":     state["pool_start"],
                "pool_end":       state["pool_end"],
                "pool_size":      pool_size,
                "pool_available": pool_size - len(state["pool_claimed"]),
                "pool_claimed":   state["pool_claimed"],
                "stream_count":   len(streams),
                "streams":        streams,
            }
            log.debug("server_info: → %s", result)
            return jsonify(result)
        except Exception as e:
            log.error("server_info: error: %s", e, exc_info=True)
            return _err(str(e))

    # ── set k-factor (stubbed — not yet in session_manager) ──────────────────

    @app.route("/api/set_spool_k_factor", methods=["POST"])
    def set_spool_k_factor():
        """⚠️ Set extrusion calibration k-factor for a spool. (stub — returns success)

        ⚠️ WRITE OPERATION — requires explicit user confirmation before calling.
        ⚠️ STUB / FIRMWARE WARNING: This route is a no-op that always returns
        `{"status": "success"}` without sending any command to the printer.
        The underlying BPM method `set_spool_k_factor()` carries a docstring
        warning ("Broken in recent Bambu firmware") and recommends
        `select_extrusion_calibration_profile` instead. The `@deprecated`
        Python decorator was removed in a later BPM update, but the firmware
        limitation stands. Use the `select_extrusion_calibration` MCP tool
        to manage calibration profiles via the supported API.
        """
        log.debug("set_spool_k_factor: called (stubbed)")
        return _ok()

    @app.route("/api/analyze_active_job")
    def analyze_active_job():
        """Take one fresh picture of the printer's camera, have the failure detector judge it, and report that
        with the failure watch's own reading of the print.

        The watch's reading (state, reason, lift, the job) comes from the monitor; the picture is judged now and
        is never fed to the monitor. ``suspect`` is a look and not an alarm. ``frame_score`` is the detector's sum
        of confidences over the boxes on the bed, not a percent. A part hidden by the gantry or out of view is not
        seen. The detector knows only a tangle of loose filament: a part that came loose can still read clear. A base64 text
        is not a look at the picture.

        Query parameters:
          printer     — printer name (required)
          categories  — comma-separated picture letters (default "X"):
                        X = picture_jpg, the fresh picture with its boxes drawn
                        C = raw_jpg, the camera's own JPEG
                        P = project_thumbnail_png + project_layout_png, the job's plate pictures

        Response fields (always present, values null when not known):
          state, reason, stage, detail, judged, lift, print_lift, run_id — the failure watch's reading
          frame_score, boxes, frame_width, frame_height, frame_error — the fresh picture's judgement
          job_name, gcode_state, layer, total_layers, progress_pct, remaining_min,
          layer_stall_minutes, telemetry_age_s — the print
          printer_detectors — one text per supported detector: off, on, or on, <sensitivity> (low, medium or high)
          last — the watch's last judged frame without its boxes, only when it is from an earlier run
          timestamp — when the picture was taken (ISO 8601, UTC)

        Error responses:
          400 {"error": "invalid_category"} — a category letter other than X, C or P
          400 {"error": "no_camera"}        — printer has no camera
          400 {"error": "not_connected"}    — MQTT session not active
          400 {"error": "stream_failed"}    — the camera frame could not be captured
        """
        log.debug("analyze_active_job: called")
        import importlib
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": "not_connected"}), 400
            cats_raw   = _rargs().get("categories", "")
            categories = [c.strip() for c in cats_raw.split(",") if c.strip()] or None
            cam = importlib.import_module("tools.camera")
            result = cam.analyze_active_job(printer_name, categories=categories)
            if "error" in result:
                return jsonify(result), 400
            return jsonify(result)
        except Exception as e:
            log.error("analyze_active_job: error: %s", e, exc_info=True)
            return jsonify({"status": "error", "message": str(e)}), 500

    # ── camera / stream routes ─────────────────────────────────────────────────

    @app.route("/api/snapshot")
    def snapshot():
        """Return a single still frame from the printer camera.

        Query parameters:
          printer        — printer name (required)
          resolution     — "native" | "1080p" | "720p" | "480p" | "360p" | "180p" (default "native")
          quality        — JPEG quality integer 1–100 (default 85), written as plain ASCII digits (at most 6:
                           "85" or "085"); any other value (out of range, or not plain digits: "5_0", "+85",
                           " 85", "٨٥", "85.5") is answered 400 {"error": "invalid_quality", "detail": ...}
                           and no frame is captured
          include_status — "true" to include live print telemetry in the response

        Named profiles (agent guidance):
          native   resolution=native  quality=85  ~1–4 MB/frame  Max fidelity
          high     resolution=1080p   quality=85  ~500KB–2MB     Close look at one spot
          standard resolution=720p    quality=75  ~200–400KB     Routine analysis ⚠️ default for agents
          low      resolution=480p    quality=65  ~80–150KB      Quick status checks
          preview  resolution=180p    quality=55  ~20–40KB       Thumbnails

        ⚠️ native resolution in polling loops burns significant tokens (4 MB/call).
        """
        log.debug("snapshot: called")
        import importlib
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": "not_connected"}), 400
            resolution     = _rargs().get("resolution", "native")
            try:
                quality = int(_rargs().get("quality", "85"))
            except (TypeError, ValueError) as exc:
                log.debug("snapshot: quality is not a number; ignoring it: %s", type(exc).__name__)
                quality = None
            if quality is not None and not _SNAPSHOT_QUALITY_RE.fullmatch(str(_rargs().get("quality", "85"))):
                quality = None
            if quality is None or not _SNAPSHOT_QUALITY_MIN <= quality <= _SNAPSHOT_QUALITY_MAX:
                return jsonify({
                    "error": "invalid_quality",
                    "detail": (f"quality must be an integer from {_SNAPSHOT_QUALITY_MIN} to "
                               f"{_SNAPSHOT_QUALITY_MAX} (got {_rargs().get('quality')!r})"),
                }), 400
            include_status = _rargs().get("include_status", "false").lower() == "true"
            cam = importlib.import_module("tools.camera")
            result = cam.get_snapshot(printer_name, resolution=resolution, quality=quality, include_status=include_status)
            if "error" in result:
                return jsonify(result), 400
            return jsonify(result)
        except Exception as e:
            log.error("snapshot: error: %s", e, exc_info=True)
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/api/detector_frame")
    def detector_frame():
        """Hand the failure detector the one frame it was sent the address of, once.

        Query parameters:
          key: the random key in the address the detector was given (required)

        It needs no admin token, since the detector cannot send one: the random key is the guard, and a
        key opens its frame once. A HEAD request answers 200 without a body and leaves the frame held.
        """
        from camera import detector
        key = request.args.get("key", "")
        if request.method == "HEAD":  # Flask runs the GET view for HEAD, so a probe must not take the frame
            return (Response(status=200, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})
                    if detector.held(key)
                    else _err("no such frame", HTTPStatus.NOT_FOUND))
        jpeg = detector.take(key)
        if jpeg is None:
            return _err("no such frame", HTTPStatus.NOT_FOUND)
        return Response(jpeg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.route("/api/stream_url")
    def stream_url():
        """Return camera stream URL information for a printer.

        Query parameters:
          printer — printer name (required)

        Returns:
          protocol        — "rtsps", "tcp_tls", or "none"
          rtsps_url       — RTSPS URL (password redacted), or null
          local_mjpeg_url — base URL of the running stream page, or null (MJPEG-era key name)
          streaming       — bool: whether a stream server is currently active
        """
        log.debug("stream_url: called")
        import importlib
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": "not_connected"}), 400
            cam = importlib.import_module("tools.camera")
            result = cam.get_stream_url(printer_name)
            return jsonify(result)
        except Exception as e:
            log.error("stream_url: error: %s", e, exc_info=True)
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/api/start_stream", methods=["POST"])
    def start_stream():
        """⚠️ Start the local camera stream server (HUD page + camera relay) for a printer.

        The page plays the camera as native video; /api/view_stream also opens it in a browser.

        Request body (JSON):
          printer — printer name (required)
          port    — optional preferred port integer

        Returns:
          url      — base stream URL http://localhost:{port}/
          port     — allocated port number
          protocol — "rtsps" or "tcp_tls"
        """
        log.debug("start_stream: called")
        import importlib
        try:
            body = _rargs()
            p, printer_name = _get_printer(body)
            if p is None:
                return jsonify({"error": "not_connected"}), 400
            port = body.get("port")
            cam = importlib.import_module("tools.camera")
            result = cam.start_stream(printer_name, port=int(port) if port is not None else None)
            if "error" in result:
                return jsonify(result), 400
            return jsonify(result)
        except Exception as e:
            log.error("start_stream: error: %s", e, exc_info=True)
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/api/stop_stream", methods=["POST"])
    def stop_stream():
        """⚠️ Stop the local camera stream server and its camera relay for a printer.

        Request body (JSON):
          printer — printer name (required)

        Returns:
          stopped — bool: True if a server was running and has been stopped
          name    — printer name
        """
        log.debug("stop_stream: called")
        import importlib
        try:
            body = _rargs()
            p, printer_name = _get_printer(body)
            if p is None:
                return jsonify({"error": "not_connected"}), 400
            cam = importlib.import_module("tools.camera")
            result = cam.stop_stream(printer_name)
            return jsonify(result)
        except Exception as e:
            log.error("stop_stream: error: %s", e, exc_info=True)
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/api/view_stream", methods=["POST"])
    def view_stream():
        """⚠️ Start the camera stream server (if not already running) and open a browser tab.

        The page plays the camera as native video (fragmented MP4 from the camera relay) with the
        HUD overlay. A repeat call focuses or reuses the printer's existing tab.

        Request body (JSON):
          printer    — printer name (required)

        Returns:
          url            — the stream page URL
          port           — stream server port
          protocol       — "rtsps" or "tcp_tls"
          opened         — bool: True if browser tab was opened
          overlay_active — always True
        """
        log.debug("view_stream: called")
        import importlib
        try:
            body = _rargs()
            p, printer_name = _get_printer(body)
            if p is None:
                return jsonify({"error": "not_connected"}), 400
            cam = importlib.import_module("tools.camera")
            result = cam.view_stream(printer_name)
            if "error" in result:
                return jsonify(result), 400
            return jsonify(result)
        except Exception as e:
            log.error("view_stream: error: %s", e, exc_info=True)
            return jsonify({"status": "error", "message": str(e)}), 500

    # ── error handler ─────────────────────────────────────────────────────────

    @app.route("/api/alerts", methods=["GET", "DELETE"])
    def alerts():
        """Return or clear pending state-change alerts for a printer.

        Query parameters:
          printer — printer name (required)
          all     — "true" to return alerts for all printers (GET only; ignores printer param)

        GET  returns pending alerts (clears queue by default).
        DELETE clears the queue without returning alerts.
        """
        log.debug("alerts: called method=%s", request.method)
        from notifications import notifications as _notifications
        try:
            if request.method == "GET":
                all_printers = _rargs().get("all", "false").lower() == "true"
                if all_printers:
                    return jsonify(_notifications.get_all_pending(clear=True))
                p, name = _get_printer(_rargs())
                if p is None:
                    return _err("no printer")
                return jsonify(_notifications.get_pending(name, clear=True))
            else:  # DELETE
                p, name = _get_printer(_rargs())
                if p is None:
                    return _err("no printer")
                _notifications.clear(name)
                return jsonify({"status": "ok"})
        except Exception as e:
            log.error("alerts: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/user_prefs", methods=["GET"])
    def get_user_pref():
        """Return the stored preference for a printer+key pair.

        Query parameters:
          printer — printer name (required)
          key     — preference key, e.g. "bed_leveling" (required)

        Returns {"key": "<printer>:<key>", "value": <value>} or {"value": null} if not set.
        No write operation — no user_permission required.
        """
        log.debug("get_user_pref: called")
        printer_name = _rargs().get("printer")
        key = _rargs().get("key")
        if not printer_name or not key:
            return _err("printer and key are required", HTTPStatus.BAD_REQUEST)
        try:
            from user_prefs import get_pref
            full_key = f"{printer_name}:{key}"
            value = get_pref(full_key)
            log.debug("get_user_pref: %s → %r", full_key, value)
            return jsonify({"key": full_key, "value": value})
        except Exception as e:
            log.error("get_user_pref: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/user_prefs", methods=["POST"])
    def set_user_pref():
        """Set a stored preference for a printer+key pair.

        JSON body:
          printer         — printer name (required)
          key             — preference key, e.g. "bed_leveling" (required)
          value           — value to store (required; any JSON-serializable type)
          user_permission — must be the JSON boolean true to store a key ending in ":watch_light", which lets
                            the server turn the chamber light on by itself; any other key ignores it

        Returns {"success": true}. A ":watch_light" key without the boolean true is answered 400
        {"error": "permission_required", "detail": ...} and nothing is stored.
        """
        log.debug("set_user_pref: called")
        args = _rargs()
        printer_name = _rargs().get("printer")
        key = _rargs().get("key")
        if not printer_name or not key:
            return _err("printer, key, and value are required", HTTPStatus.BAD_REQUEST)
        if "value" not in args:
            return _err("printer, key, and value are required", HTTPStatus.BAD_REQUEST)
        from tools.system import _pref_refused
        full_key = f"{printer_name}:{key}"
        if _pref_refused(full_key, _rargs().get("user_permission")):
            return jsonify({"error": "permission_required",
                            "detail": f"{full_key} turns the chamber light on by itself: store it only with "
                                      f"user_permission=true"}), HTTPStatus.BAD_REQUEST
        try:
            from user_prefs import set_pref
            value = _rargs().get("value")
            set_pref(full_key, value)
            log.debug("set_user_pref: %s ← %r", full_key, value)
            return jsonify({"success": True})
        except Exception as e:
            log.error("set_user_pref: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.errorhandler(500)
    def handle_500(e):
        import traceback
        log.error("handle_500: unhandled exception: %s", e, exc_info=True)
        return jsonify({"status": "error", "message": str(e), "stacktrace": traceback.format_exc()}), 500

    # ── Monitoring data routes (served directly — no compress_if_large overhead) ──

    @app.route("/api/monitoring_data")
    def monitoring_data_route():
        """Return all telemetry history fields as raw JSON (rolling 60 min)."""
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
            from data_collector import data_collector
            data = data_collector.get_all_data(printer_name)
            if data is None:
                return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
            return jsonify(data)
        except Exception as e:
            log.error("monitoring_data: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/monitoring_history")
    def monitoring_history_route():
        """Return telemetry history summary (default) or full raw time-series (raw=true)."""
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
            raw = _rargs().get("raw", "false").lower() == "true"
            from data_collector import data_collector
            data = data_collector.get_all_data(printer_name) if raw else data_collector.get_summary(printer_name)
            if data is None:
                return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
            from camera import job_monitor as _jm
            health_history = _jm.get_watch_history(printer_name)
            if health_history:
                if raw:
                    data["health"] = health_history
                else:
                    health_stats: dict = {}
                    for field in _HEALTH_FIELDS:
                        values = [r[field] for r in health_history if r.get(field) is not None]
                        if values:
                            health_stats[field] = {
                                "min":   round(min(values), 4),
                                "max":   round(max(values), 4),
                                "avg":   round(sum(values) / len(values), 4),
                                "last":  round(values[-1], 4),
                                "count": len(values),
                            }
                    if health_stats:
                        data["health"] = health_stats
            return jsonify(data)
        except Exception as e:
            log.error("monitoring_history: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/monitoring_series")
    def monitoring_series_route():
        """Return the rolling 60-min time-series for a single telemetry field."""
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
            field = _rargs().get("field")
            if not field:
                return jsonify({"error": "field parameter required"}), HTTPStatus.BAD_REQUEST
            from data_collector import data_collector
            if field in _HEALTH_FIELDS:
                from camera import job_monitor as _jm
                if data_collector.get_summary(printer_name) is None:
                    return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
                history = _jm.get_watch_history(printer_name)
                series_data = [{"t": r["ts"], "v": r[field]} for r in history if r.get(field) is not None]
                return jsonify({"field": field, "series": {"name": field, "data": series_data}})
            series = data_collector.get_collection(printer_name, field)
            if series is None:
                if data_collector.get_summary(printer_name) is None:
                    return jsonify({"error": "not_connected"}), HTTPStatus.BAD_REQUEST
                return jsonify({"error": f"Unknown field: {field!r}"}), HTTPStatus.BAD_REQUEST
            return jsonify({"field": field, "series": series})
        except Exception as e:
            log.error("monitoring_series: error: %s", e, exc_info=True)
            return _err(str(e))

    @app.route("/api/charts", methods=["GET"])
    def charts_route():
        """Render and return the live telemetry dashboard HTML for a printer.

        GET /api/charts?printer=<name>
        Returns Content-Type: text/html. SVG panels refresh via AJAX every 30 s.
        """
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return Response(
                    f"<html><body style='background:#0d1117;color:#ff7b72;font-family:sans-serif;padding:40px'>"
                    f"<h2>Printer '{_html_escape(_rargs().get('printer', '?'))}' not connected</h2></body></html>",
                    mimetype="text/html",
                ), HTTPStatus.BAD_REQUEST
            from tools.charts import render_charts_html
            html = render_charts_html(printer_name)
            if isinstance(html, dict):
                return Response(
                    "<html><body style='background:#0d1117;color:#ff7b72;font-family:sans-serif;padding:40px'>"
                    "<h2>No telemetry for that printer yet</h2></body></html>",
                    mimetype="text/html",
                ), HTTPStatus.BAD_REQUEST
            return Response(html, mimetype="text/html")
        except Exception as e:
            log.error("charts_route: error: %s", e, exc_info=True)
            return Response(
                f"<html><body style='background:#0d1117;color:#ff7b72;font-family:sans-serif;padding:40px'>"
                f"<h2>Error: {_html_escape(str(e))}</h2></body></html>",
                mimetype="text/html",
            ), HTTPStatus.INTERNAL_SERVER_ERROR

    @app.route("/api/charts_panels", methods=["GET"])
    def charts_panels_route():
        """Return refreshed SVG panels as JSON for AJAX updates.

        GET /api/charts_panels?printer=<name>
        Returns {"panels": [svg, ...], "ts": "<timestamp>"} or {"error": "..."}.
        """
        try:
            p, printer_name = _get_printer(_rargs())
            if p is None:
                return jsonify({"error": f"Printer '{_rargs().get('printer', '?')}' not connected"}), HTTPStatus.BAD_REQUEST
            from tools.charts import render_charts_panels
            result = render_charts_panels(printer_name)
            return jsonify(result)
        except Exception as e:
            log.error("charts_panels_route: error: %s", e, exc_info=True)
            return jsonify({"error": str(e)}), HTTPStatus.INTERNAL_SERVER_ERROR

    log.debug("_build_app: → app built with %d routes", len(list(app.url_map.iter_rules())))
    return app


# ── Server lifecycle ───────────────────────────────────────────────────────────


def _register_mdns(port: int) -> None:
    """Register a Zeroconf/mDNS service so non-MCP clients can discover the API port."""
    global _zc_instance, _zc_info
    try:
        import socket
        from zeroconf import ServiceInfo, Zeroconf

        from tools.management import get_configured_printers
        printers_result = get_configured_printers()
        printer_names = ",".join(p["name"] for p in printers_result.get("printers", []))

        props = {
            "version": SERVER_VERSION,
            "api_url": public_url.base(port) + "/api",
            "printers": printer_names,
        }
        info = ServiceInfo(
            "_bambu-mcp._tcp.local.",
            "bambu-mcp._bambu-mcp._tcp.local.",
            addresses=[socket.inet_aton(socket.gethostbyname(public_url.public_host()))],
            port=port,
            properties=props,
        )
        zc = Zeroconf()
        zc.register_service(info)
        _zc_instance = zc
        _zc_info = info
        log.info("mDNS: registered _bambu-mcp._tcp.local. on port %d", port)
    except Exception as exc:
        log.warning("mDNS: registration failed (non-fatal): %s", exc)


def _unregister_mdns() -> None:
    """Deregister the Zeroconf/mDNS service and close the Zeroconf instance."""
    global _zc_instance, _zc_info
    if _zc_instance is None:
        return
    try:
        if _zc_info is not None:
            _zc_instance.unregister_service(_zc_info)
        _zc_instance.close()
        log.info("mDNS: deregistered _bambu-mcp._tcp.local.")
    except Exception as exc:
        log.warning("mDNS: deregistration failed (non-fatal): %s", exc)
    finally:
        _zc_instance = None
        _zc_info = None


def is_answering() -> bool:
    """True when the REST API is up: its thread is alive and it answers, or is busy with one long request.

    It serves one request at a time, so a slow file transfer must not read as a dead server.
    """
    import urllib.error
    import urllib.request
    if not _port or not is_running():
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{_port}/api/server_info", timeout=2) as resp:
            return resp.status == 200
    except urllib.error.URLError as exc:
        log.debug("is_answering: request failed: %s", type(exc).__name__)
        return isinstance(exc.reason, TimeoutError)
    except TimeoutError as exc:
        log.debug("is_answering: request timed out; treating the server as busy: %s", type(exc).__name__)
        return True
    except OSError as exc:
        log.debug("is_answering: connection failed: %s", type(exc).__name__)
        return False


DETECTOR_FRAME_ROUTE = "/api/detector_frame"


def _redact_key(text: str) -> str:
    """Hide the one-use key in a text that names the frame route. Any other text stays as it is."""
    if DETECTOR_FRAME_ROUTE not in unquote(text):
        return text
    return re.sub(r'key=[^\s&"\']*', "key=<redacted>", text)


def bind_api_server(host: str, port: int, app):
    """Bind the REST server on host:port and return it, not yet serving; start() serves it.

    One non-frame request is in the app at a time. Its turn runs from the call of the app to the last byte
    of its answer, and is given back however that ends. The detector frame route takes no turn, whatever
    the method: the detector must fetch its frame while a slow request holds the turn. A client that has
    connected and sent nothing holds no turn. Each connection runs in a daemon thread, so shutdown()
    returns at once with a request waiting or running.
    """
    import socketserver
    from urllib.parse import urlsplit
    from wsgiref.simple_server import ServerHandler, WSGIRequestHandler, WSGIServer

    turn = threading.Lock()

    class _Server(socketserver.ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class _Handler(WSGIRequestHandler):
        def handle(self):
            # The request line and headers are read before any turn, as wsgiref's own handle() reads them.
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = self.request_version = self.command = ""
                self.send_error(414)
                return
            if not self.parse_request():
                return
            if unquote(urlsplit(self.path).path) == DETECTOR_FRAME_ROUTE:  # any method: Flask refuses the rest with 405
                self._answer()
                return
            with turn:
                self._answer()

        def _answer(self):
            handler = ServerHandler(self.rfile, self.wfile, self.get_stderr(), self.get_environ(), multithread=False)
            handler.request_handler = self
            handler.run(self.server.get_app())

        def _redacted(self, args):
            """Each text argument is judged by its own words, so a refused request line is covered too."""
            return tuple(_redact_key(a) if isinstance(a, str) else a for a in args)

        def log_message(self, fmt, *args):
            template = "http: " + fmt  # the server's own format; args stay lazy
            log.debug(template, *self._redacted(args))

        def log_error(self, fmt, *args):
            template = "http error: " + fmt  # the server's own format; args stay lazy
            log.warning(template, *self._redacted(args))

        def get_stderr(self):
            import io
            class _LogWriter(io.RawIOBase):
                def write(self, text):  # wsgiref and Flask write text only
                    log.warning("wsgiref stderr: %s", text.rstrip())
                    return len(text)
            return _LogWriter()

    server = _Server((host, port), _Handler)
    server.set_app(app)
    return server


def start(port: int | None = None, log_level_setter=None) -> int:
    """
    Start the bambu-mcp-api HTTP server in a background non-daemon thread.

    If the server is already running, returns the current port immediately without
    starting a second instance. On first call, builds the Flask app, allocates a
    port from the shared ephemeral pool (IANA RFC 6335 range 49152–65535), binds a
    REST server (bind_api_server) to 0.0.0.0:{port} before it returns, and starts the serve_forever
    loop in a named thread ("bambu-mcp-api"). A port that another process took after the
    pool's check is skipped and the next pool port is tried.

    Port selection:
      - If BAMBU_API_PORT env var is set, it is used as a preferred-port hint (tried
        first; rotates to next available pool port if taken).
      - The *port* argument overrides BAMBU_API_PORT when provided.
      - Preferred values outside the pool range are still attempted before rotation.

    Args:
        port: Preferred TCP port.  If None, BAMBU_API_PORT env var is used as hint
              (or pool rotation starts from BAMBU_PORT_POOL_START = 49152 by default).
              Ignored if the server is already running.
        log_level_setter: Optional callable(level_name: str) -> str injected by
              server.py so HTTP routes can change the root log level without a
              circular import.

    Returns:
        The port the server is (or was already) listening on.

    Raises:
        RuntimeError: If Flask is unavailable or the app fails to build.
        OSError: If the port pool is exhausted (every pool port is in use).
    """
    global _flask_app, _server_thread, _werkzeug_server, _port, _log_level_setter
    if log_level_setter is not None:
        _log_level_setter = log_level_setter
    log.debug("start: called port=%s", port)

    if _server_thread is not None and _server_thread.is_alive():
        log.info("start: already running on port %s", _port)
        return _port

    # Resolve preferred port: explicit arg → env var → no preference
    if port is None:
        env_port = os.environ.get("BAMBU_API_PORT")
        port = int(env_port) if env_port else None

    _flask_app = _build_app()
    if _flask_app is None:
        log.error("start: failed to build Flask app")
        raise RuntimeError("bambu-mcp-api: Flask unavailable")

    import logging as _logging
    _logging.getLogger("werkzeug").setLevel(_logging.WARNING)
    _app = _flask_app  # capture reference at start time

    def _safe_app(environ, start_response):
        try:
            return _app(environ, start_response)
        except Exception as exc:
            log.error("wsgi: unhandled app exception: %s", exc, exc_info=True)
            try:
                start_response("500 Internal Server Error",
                               [("Content-Type", "text/plain"), ("Content-Length", "21")])
            except Exception as err:
                log.debug("wsgi: could not start the 500 response: %s", type(err).__name__)
            return [b"Internal Server Error"]

    # Bind here, not on the server thread: the pool only probes a port, so another process can take
    # it before the bind. A port that will not bind stays claimed while the next one is tried.
    from port_pool import port_pool as _pp
    lost: list[int] = []
    try:
        while True:
            _port = _pp.allocate(preferred=port)
            try:
                bound = bind_api_server("0.0.0.0", _port, _safe_app)
                break
            except OSError as exc:
                log.warning("start: port %d would not bind (%s); trying the next", _port, type(exc).__name__)
                lost.append(_port)
                port = None
    except OSError:
        _port = 0
        raise
    finally:
        for taken in lost:
            _pp.release(taken)
    _werkzeug_server = bound
    log.debug("start: bound port %d from pool", _port)

    def _run():
        log.info("start: _run: serving on http://0.0.0.0:%s", _port)
        try:
            bound.serve_forever()
            log.info("start: _run: serve_forever returned (server stopped normally)")
        except Exception as exc:
            log.error("start: _run: FATAL: %s", exc, exc_info=True)
        finally:
            bound.server_close()

    _server_thread = threading.Thread(target=_run, name="bambu-mcp-api", daemon=False)
    _server_thread.start()
    log.info("bambu-mcp-api started on http://localhost:%s  (docs: http://localhost:%s/api/docs)", _port, _port)
    _register_mdns(_port)
    return _port


def stop() -> None:
    """
    Shut down the bambu-mcp-api HTTP server and release the server thread.

    Calls shutdown() on the wsgiref server, which causes serve_forever() to return
    and the server thread to exit. Releases the allocated port back to the shared
    ephemeral pool so other listeners can reuse it.  Safe to call when not running
    — no-op in that case.  After stop(), is_running() returns False and start() can
    be called again.
    """
    global _server_thread, _werkzeug_server, _port
    log.debug("stop: called")
    _unregister_mdns()
    if _werkzeug_server is not None:
        try:
            _werkzeug_server.shutdown()
            log.info("stop: werkzeug server shut down")
        except Exception as e:
            log.warning("stop: shutdown error: %s", e, exc_info=True)
        _werkzeug_server = None
    if _port:
        try:
            from port_pool import port_pool as _pp
            _pp.release(_port)
            log.debug("stop: released port %d to pool", _port)
        except Exception as e:
            log.warning("stop: port release error: %s", e, exc_info=True)
        _port = 0
    _server_thread = None
    log.info("stop: bambu-mcp-api stopped")


def is_running() -> bool:
    """Return True if the server thread exists and is currently alive."""
    log.debug("is_running: called → %s", _server_thread is not None and _server_thread.is_alive())
    return _server_thread is not None and _server_thread.is_alive()


def get_url() -> str:
    """Return the base URL of the HTTP API server (e.g. 'http://localhost:49152')."""
    log.debug("get_url: called → port=%s", _port)
    return public_url.base(_port)


def get_port() -> int:
    """Return the TCP port the HTTP API server is currently bound to (0 if not running)."""
    log.debug("get_port: called → %d", _port)
    return _port
