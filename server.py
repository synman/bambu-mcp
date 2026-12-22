"""
server.py — Bambu Lab MCP Server entry point.

Registers all tools, resources, and prompts with the MCP SDK (see sdk.py).
On startup: loads all MQTT sessions for configured printers.
On shutdown: stops all MQTT sessions cleanly.

Usage:
  python server.py                    # stdio transport (default, for Claude Desktop)
  python server.py --transport sse    # SSE transport
"""

import atexit
import logging
import os
import signal
import sys
import threading

import setproctitle
from pathlib import Path

import admin_gate
import public_url
import sdk

# ── Knowledge modules ──────────────────────────────────────────────────────────
from resources.rules import (
    get_global_rules,
    get_printer_app_rules,
    get_printer_manager_rules,
    get_bambu_mcp_rules,
)
from prompts.context import bambu_system_context

# ── Tool modules ───────────────────────────────────────────────────────────────
from tools._registry import register_tools

_log_level = logging.ERROR
_log_file = Path(os.environ.get("BAMBU_MCP_LOG_FILE") or Path(__file__).parent / "bambu-mcp.log")
_file_handler = logging.FileHandler(_log_file, encoding="utf-8")
_file_handler.setLevel(_log_level)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
))
# Stderr capped at WARNING regardless of log level — prevents Copilot stdio pipe overflow
_stream_handler = logging.StreamHandler()
_stream_handler.setLevel(logging.WARNING)
_stream_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
_root = logging.getLogger()
_root.setLevel(_log_level)
_root.addHandler(_file_handler)
_root.addHandler(_stream_handler)
logging.getLogger("bpm").setLevel(logging.ERROR)
log = logging.getLogger("bambu-mcp")

# One line per tool call reaches the log file whatever the root level is.
_calls_handler = logging.FileHandler(_log_file, encoding="utf-8")
_calls_handler.setFormatter(_file_handler.formatter)
sdk.calls.setLevel(logging.INFO)
sdk.calls.addHandler(_calls_handler)
sdk.calls.propagate = False

# ── Runtime log-level management ───────────────────────────────────────────────
_LOG_LEVEL_CYCLE = [logging.DEBUG, logging.INFO, logging.WARNING]


def set_log_level(level_name: str, bpm_level_name: str | None = None) -> str:
    """Update the root logger and file handler to *level_name* (case-insensitive).

    The stderr handler is intentionally left at WARNING to avoid flooding the
    Copilot stdio MCP transport.  The bpm logger is never implicitly changed
    by a root-level change — pass *bpm_level_name* to set it explicitly (it
    is left alone when omitted). Both loggers boot at ERROR; live control
    is this function (and the /api/set_log_level, /api/set_bpm_verbose
    routes it backs) — no env var seeds either level anymore.
    """
    level = getattr(logging, level_name.upper(), None)
    if level is None:
        raise ValueError(f"Unknown log level: {level_name!r}")
    _root.setLevel(level)
    _bpm_logger = logging.getLogger("bpm")
    if bpm_level_name is not None:
        bpm_level = getattr(logging, bpm_level_name.upper(), None)
        if bpm_level is None:
            raise ValueError(f"Unknown bpm log level: {bpm_level_name!r}")
        _bpm_logger.setLevel(bpm_level)
    # The file handler is shared by every logger that propagates to root, so it
    # must admit whichever of root/bpm currently wants more detail — otherwise
    # a bpm level set lower than root's is silently discarded at the handler
    # even though the bpm logger itself would emit the record.
    _bpm_effective = _bpm_logger.level or _bpm_logger.getEffectiveLevel()
    _file_handler.setLevel(min(level, _bpm_effective))
    log.warning(
        "Log level changed to %s (bpm=%s)",
        logging.getLevelName(level),
        logging.getLevelName(_bpm_logger.level),
    )
    return logging.getLevelName(level)


def _cycle_log_level() -> None:
    """Cycle the root logger through DEBUG → INFO → WARNING → DEBUG (SIGUSR1 handler)."""
    current = _root.level
    idx = _LOG_LEVEL_CYCLE.index(current) if current in _LOG_LEVEL_CYCLE else 2
    next_level = _LOG_LEVEL_CYCLE[(idx + 1) % len(_LOG_LEVEL_CYCLE)]
    set_log_level(logging.getLevelName(next_level))


def _cycle_bpm_log_level() -> None:
    """Cycle the bpm logger ONLY through DEBUG → INFO → WARNING → DEBUG (SIGUSR2 handler).

    Root/file level is left untouched — passed back to set_log_level unchanged.
    """
    bpm_logger = logging.getLogger("bpm")
    current = bpm_logger.level
    idx = _LOG_LEVEL_CYCLE.index(current) if current in _LOG_LEVEL_CYCLE else 2
    next_level = _LOG_LEVEL_CYCLE[(idx + 1) % len(_LOG_LEVEL_CYCLE)]
    set_log_level(logging.getLevelName(_root.level), bpm_level_name=logging.getLevelName(next_level))

# ── MCP server ─────────────────────────────────────────────────────────────
# Version of record. Bumped by hand with every change to a serving file; hooks/version_bump_gate.py
# blocks a commit that skips it, and pyproject.toml must read the same string (test_version.py).
__version__ = "1.5.0"

mcp = sdk.make_server(
    "bambu-mcp",
    instructions=(
        "Bambu Lab 3D printers over the LAN: state, prints, filament, climate, files, camera and calibration. "
        "Search for these tools for any question about, or change to, a Bambu printer or its job.\n"
        "Every tool that changes a printer needs user_permission=True, set only after the user approves that exact "
        "action. Every failure inside a tool comes back as {\"error\": \"<reason>\"}.\n"
        "Skills, load the one that fits before you start: printing (start and control a print), printer-state (job, "
        "stages, faults, pauses, temperatures), filament (AMS, spools, drying, K values, nozzles), print-watch (is the "
        "print failing, detectors, alerts), camera-and-charts (snapshots, streams, dashboards), flow-tile-judge (flow "
        "calibration tiles and max flow tower from a photo), raw-commands (G-code, MQTT, protocol and enum facts).\n"
        "If a skill does not load, call get_skill(name), or read skill://<name>/SKILL.md as a resource."
    ),
    version=__version__,
    skills=sdk.SKILLS_DIR,
)

# ── Register tools ─────────────────────────────────────────────────────────────
register_tools(mcp)

# ── Register resources ─────────────────────────────────────────────────────────
_RESOURCES = [
    ("bambu://rules/global",            get_global_rules,           "Global copilot behavioral rules (live, sensitive values redacted)"),
    ("bambu://rules/printer-app",       get_printer_app_rules,      "the print app rules file (live, redacted)"),
    ("bambu://rules/printer-manager",   get_printer_manager_rules,  "bambu-printer-manager rules file (live, redacted)"),
    ("bambu://rules/bambu-mcp",         get_bambu_mcp_rules,        "bambu-mcp project rules file (live, redacted)"),
]

for _uri, _fn, _desc in _RESOURCES:
    mcp.add_resource(
        sdk.FunctionResource(
            uri=_uri,
            name=_uri.split("/")[-1],
            description=_desc,
            mime_type="text/plain",
            fn=_fn,
        )
    )

# ── Alert subscription resource template ──────────────────────────────────────
@mcp.resource(
    "bambu://alerts/{name}",
    description=(
        "Per-printer push alert feed. Subscribe to receive notifications when high-visibility "
        "printer state transitions occur (job start/finish/fail, HMS errors, health changes). "
        "Returns pending alerts as JSON array. Clear them after reading via get_pending_alerts(). "
        "Each alert carries a type, a severity and a type-specific payload."
    ),
    mime_type="application/json",
)
def _get_alerts_resource(name: str) -> str:
    """Return pending alerts for a printer as a JSON array (non-destructive read)."""
    import json
    try:
        from notifications import notifications as _notif
        alerts = _notif.get_pending(name, clear=False)
        return json.dumps(alerts, default=str)
    except Exception:
        return "[]"

# ── Register prompt ────────────────────────────────────────────────────────────
@mcp.prompt(
    name="bambu_system_context",
    description=(
        "Load full Bambu Lab MCP system context: behavioral rules, escalation policy, "
        "tool inventory, write protection rules, and authoritative sources. "
        "Call this at the start of every Bambu Lab session."
    ),
)
def _bambu_system_context_prompt() -> str:
    return bambu_system_context()


# ── Lifecycle ──────────────────────────────────────────────────────────────────
def _startup() -> None:
    """Start MQTT sessions for all configured printers and wire data_collector + job_monitor."""
    try:
        from session_manager import session_manager
        from data_collector import data_collector
        from auth import get_configured_printer_names

        printer_names = get_configured_printer_names()
        if not printer_names:
            log.info("No printers configured. Use add_printer(..., user_permission=True) to add one.")
            return

        session_manager.start_all()

        for name in printer_names:
            data_collector.register_printer(name)

            def _data_cb(n: str = name) -> None:
                p = session_manager.get_printer(n)
                if p is not None:
                    data_collector.on_update(n, p)

            session_manager.register_update_callback(_data_cb)

        # Wire job monitor — auto-reference + 60s analysis loop per printer.
        try:
            from camera import job_monitor
            for name in printer_names:
                job_monitor.register(name)
                session_manager.register_update_callback(
                    lambda n=name: job_monitor.on_update(n)
                )
                log.info("job_monitor: registered for %s", name)
        except Exception as exc:
            log.warning("job_monitor startup error (monitor disabled): %s", exc)

        log.info(f"Started sessions for {len(printer_names)} printer(s): {printer_names}")

        # Wire notification manager — captures event loop for out-of-band resource push.
        # _startup() runs in a non-async daemon thread, so there is no running event
        # loop.  Create one explicitly rather than relying on get_event_loop().
        try:
            from notifications import notifications as _notifications
            import asyncio
            loop = asyncio.new_event_loop()
            _notifications.wire_mcp_server(mcp, loop)
        except Exception as exc:
            log.warning("notifications wiring error (push disabled): %s", exc)

    except Exception as exc:
        log.warning(f"Startup error (sessions not started): {exc}")

    try:
        import api_server
        api_server.SERVER_VERSION = __version__
        api_server.start(log_level_setter=set_log_level)
    except Exception as exc:
        log.warning(f"API server startup error: {exc}")


def _shutdown() -> None:
    """Stop all MQTT sessions, camera streams, and job monitors on exit."""
    # api_server runs autonomously in a non-daemon thread — do not stop it here.
    # It keeps the process alive after the MCP stdio transport exits, and is
    # terminated only when the process is explicitly killed.
    try:
        from camera import job_monitor
        job_monitor.stop_all()
    except Exception as exc:
        log.warning(f"job_monitor shutdown error: {exc}")
    try:
        from camera.mjpeg_server import mjpeg_server
        mjpeg_server.stop_all()
    except Exception as exc:
        log.warning(f"Camera shutdown error: {exc}")
    try:
        from session_manager import session_manager
        session_manager.stop_all()
        log.info("All printer sessions stopped.")
    except Exception as exc:
        log.warning(f"Shutdown error: {exc}")


atexit.register(_shutdown)

# How long a stdio server whose session is gone may spend stopping before it exits regardless.
_STDIO_EXIT_GRACE_S = 10


def _stdio_teardown() -> None:
    """End a server once its transport is gone: stop everything, then guarantee the exit.

    EOF on stdin means the session that spawned this process died, and nothing else will ever use
    it. atexit cannot do this job: the interpreter joins every non-daemon thread (bpm's MQTT loop
    and watchdog, the REST API) before it runs atexit handlers, so with a printer configured
    _shutdown never ran and the orphan kept analysing the camera. Stop those threads here instead.
    The timer is the backstop for a stop that blocks (bpm quit() joins its threads without a
    timeout) and is a daemon, so it never keeps a clean exit waiting.
    """
    backstop = threading.Timer(_STDIO_EXIT_GRACE_S, os._exit, args=(0,))
    backstop.daemon = True
    backstop.start()
    _shutdown()
    try:
        import api_server
        api_server.stop()
    except Exception as exc:
        log.warning(f"API server shutdown error: {exc}")


def _signal_handler(signum: int, _frame) -> None:
    """Log the signal that killed us, then exit (atexit._shutdown will fire)."""
    sig_name = signal.Signals(signum).name
    log.warning("Received %s — shutting down", sig_name)
    sys.exit(128 + signum)


for _sig in (signal.SIGTERM, signal.SIGINT):
    signal.signal(_sig, _signal_handler)

signal.signal(signal.SIGUSR1, lambda _sig, _frame: _cycle_log_level())
signal.signal(signal.SIGUSR2, lambda _sig, _frame: _cycle_bpm_log_level())


def _http_app(host: str, port: int):
    """The MCP mount behind the admin gate, answering to its public name and to this machine."""
    from mcp.server.transport_security import TransportSecuritySettings

    public = public_url.public_host()
    proxied = [n.strip() for n in os.environ.get("BAMBU_MCP_ALLOWED_HOSTS", "").split(",") if n.strip()]
    names = [public, f"{public}:*", *proxied, "127.0.0.1:*", "localhost:*"]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=names,
        allowed_origins=[f"{scheme}://{n}" for n in names for scheme in ("http", "https")],
    )
    import api_server
    return admin_gate.McpGate(sdk.http_app(mcp, host=host, port=port, security=security), __version__,
                              rest_ok=api_server.is_answering)


def _serve_http(host: str, port: int) -> None:
    import uvicorn

    uvicorn.run(_http_app(host, port), host=host, port=port, log_level="warning")


# ── Main ───────────────────────────────────────────────────────────────────────
def main() -> None:
    """Entry point for the bambu-mcp CLI script."""
    setproctitle.setproctitle("bambu-mcp")
    transport = "stdio"
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg in ("--transport", "-t") and i < len(sys.argv) - 1:
            transport = sys.argv[i + 1]
        elif arg in ("sse", "stdio", "streamable-http"):
            transport = arg

    if transport == "streamable-http":
        import atexit
        import threading
        import daemon_port as _dp
        _host = _dp.daemon_host()
        admin_gate.check_exposure(_host)
        _dp.ensure_singleton()  # hard stop if a live daemon already exists
        _dp.set_daemon_mode(True)
        _port = _dp.resolve_port()
        _dp.write_pid_file()
        _dp.write_port_file(_port)
        atexit.register(_dp.cleanup_files)
        # Run startup in a background thread — printer SSL handshakes can block
        # for 30+ seconds, exceeding the daemon script's port-file wait window.
        threading.Thread(target=_startup, daemon=True, name="bambu-mcp-startup").start()
        log.info(f"Starting Bambu Lab MCP server (transport: {transport}, port: {_port})")
        try:
            _serve_http(_host, _port)
        finally:
            _stdio_teardown()   # bpm's threads are not daemons; without this a SIGTERM never ends us
    elif transport == "stdio":
        # Run startup in a background thread so mcp.run() can respond to the
        # MCP initialize request immediately. Copilot CLI has a 60s init timeout;
        # printer SSL handshakes block startup long enough to exceed it. Tools
        # are available instantly — printer sessions connect in the background
        # and become fully functional once established.
        import threading
        threading.Thread(target=_startup, daemon=True, name="bambu-mcp-startup").start()
        log.info(f"Starting Bambu Lab MCP server (transport: {transport})")
        mcp.run(transport=transport)
        log.info("stdin closed: the session that started this server is gone, shutting down")
        _stdio_teardown()
    else:
        _startup()
        log.info(f"Starting Bambu Lab MCP server (transport: {transport})")
        mcp.run(transport=transport)


if __name__ == "__main__":
    main()
