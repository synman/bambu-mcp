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
import logs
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

_log_file = Path(os.environ.get("BAMBU_MCP_LOG_FILE") or Path(__file__).parent / "bambu-mcp.log")
logs.start(_log_file)
log = logging.getLogger("bambu_mcp.server")

# ── Runtime log-level management ───────────────────────────────────────────────
_LOG_LEVEL_CYCLE = [logging.DEBUG, logging.INFO, logging.WARNING]


def _next_level(current: int) -> str:
    idx = _LOG_LEVEL_CYCLE.index(current) if current in _LOG_LEVEL_CYCLE else 2
    return logging.getLevelName(_LOG_LEVEL_CYCLE[(idx + 1) % len(_LOG_LEVEL_CYCLE)])


def _cycle_log_level() -> None:
    """Cycle the server's own level through DEBUG → INFO → WARNING → DEBUG (SIGUSR1 handler)."""
    logs.set_level(_next_level(logging.getLogger(logs.PACKAGE).level))


def _cycle_bpm_log_level() -> None:
    """Cycle the bpm logger only through DEBUG → INFO → WARNING → DEBUG (SIGUSR2 handler)."""
    logs.set_level(logs.level(), bpm_level_name=_next_level(logging.getLogger("bpm").level))

# ── MCP server ─────────────────────────────────────────────────────────────
# Version of record. Bumped by hand with every change to a serving file; hooks/version_bump_gate.py
# blocks a commit that skips it, and pyproject.toml must read the same string (test_version.py).
__version__ = "1.26.2"

_SERVE_SKILLS_VAR = "BAMBU_MCP_SERVE_SKILLS"
_INSTRUCTIONS_HEAD = (
    "Bambu Lab 3D printers over the LAN: state, prints, filament, climate, files, camera and calibration. "
    "Search for these tools for any question about, or change to, a Bambu printer or its job.\n"
    "Every tool that changes a printer needs user_permission=True, set only after the user approves that exact "
    "action. Every failure inside a tool comes back as {\"error\": \"<reason>\"}.\n"
    "Skills, load the one that fits before you start: printing (start and control a print), printer-state (job, "
    "stages, faults, pauses, temperatures), filament (AMS, spools, drying, K values, nozzles), print-watch (is the "
    "print failing, detectors, alerts), camera-and-charts (snapshots, streams, dashboards), flow-tile-judge (flow "
    "calibration tiles and max flow tower from a photo), print-flaw-tune (one rough or stringy spot on a finished "
    "print), temperature-tower (pick a nozzle temperature from a tower), purge-tune (waste and color bleed at filament changes), cad-design (design a part to print, check the model and slice it), raw-commands (G-code, MQTT, protocol and enum facts).\n"
)
_LAST_SERVED = "If a skill does not load, call get_skill(name), or read skill://<name>/SKILL.md as a resource."
_LAST_PLUGIN = ("The plugin that started this server brings these skills, so load them by name. "
                "If one does not load, call get_skill(name).")


def _serve_skills(environ=None) -> bool:
    """False only when BAMBU_MCP_SERVE_SKILLS is 0: the plugin that started this server delivers them."""
    env = os.environ if environ is None else environ
    return env.get(_SERVE_SKILLS_VAR, "").strip() != "0"


def _instructions(serve_skills: bool) -> str:
    """The server instructions. Only the last sentence depends on whether this server serves skills."""
    return _INSTRUCTIONS_HEAD + (_LAST_SERVED if serve_skills else _LAST_PLUGIN)


mcp = sdk.make_server(
    "bambu-mcp",
    instructions=_instructions(_serve_skills()),
    version=__version__,
    skills=sdk.SKILLS_DIR if _serve_skills() else None,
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
    except Exception as exc:
        log.warning("pending alerts resource failed; returning an empty list: %s", type(exc).__name__)
        return "[]"

from notifications import notifications as _notifications  # noqa: E402

_notifications.wire_push(lambda name: sdk.push_resource_updated(mcp, f"bambu://alerts/{name}"))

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
    """Wire telemetry and the job health monitor, then start a session per configured printer."""
    try:
        from session_manager import session_manager
        from data_collector import data_collector
        from auth import get_configured_printer_names

        # One callback for every printer, wired before any session starts. It registers a printer
        # on its first update, so one added later is watched like the ones configured at startup.
        def _watch(name: str) -> None:
            printer = session_manager.get_printer(name)
            if printer is None:
                return
            data_collector.register_printer(name)
            data_collector.on_update(name, printer)
            try:
                from camera import job_monitor
                job_monitor.register(name)
                job_monitor.on_update(name)
            except Exception as exc:
                log.warning("job_monitor error for %s (monitor disabled): %s", name, exc)

        session_manager.register_update_callback(_watch)

        printer_names = get_configured_printer_names()
        if not printer_names:
            log.info("No printers configured. Use add_printer(..., user_permission=True) to add one.")
        for name in printer_names:
            data_collector.register_printer(name)
        session_manager.start_all()

    except Exception as exc:
        log.warning("Startup error (sessions not started): %s", exc)

    try:
        import api_server
        api_server.SERVER_VERSION = __version__
        api_server.start(log_level_setter=logs.set_level)
    except Exception as exc:
        log.warning("API server startup error: %s", exc)
    try:
        import alert_outlet
        alert_outlet.start()
    except Exception as exc:
        log.warning("Alert plug-in startup error: %s", type(exc).__name__)


def _shutdown() -> None:
    """Stop all MQTT sessions, camera streams, and job monitors on exit."""
    # api_server runs autonomously in a non-daemon thread — do not stop it here.
    # It keeps the process alive after the MCP stdio transport exits, and is
    # terminated only when the process is explicitly killed.
    try:
        import alert_outlet
        alert_outlet.stop()
    except Exception as exc:
        log.warning("Alert plug-in shutdown error: %s", type(exc).__name__)
    try:
        from camera import job_monitor
        job_monitor.stop_all()
    except Exception as exc:
        log.warning("job_monitor shutdown error: %s", exc)
    try:
        from camera.mjpeg_server import mjpeg_server
        mjpeg_server.stop_all()
    except Exception as exc:
        log.warning("Camera shutdown error: %s", exc)
    try:
        from session_manager import session_manager
        session_manager.stop_all()
        log.info("All printer sessions stopped.")
    except Exception as exc:
        log.warning("Shutdown error: %s", exc)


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
        log.warning("API server shutdown error: %s", exc)


def _signal_handler(signum: int, _frame) -> None:
    """Log the signal that killed us, then exit (atexit._shutdown will fire)."""
    sig_name = signal.Signals(signum).name
    log.warning("Received %s — shutting down", sig_name)
    sys.exit(128 + signum)


for _sig in (signal.SIGTERM, signal.SIGINT):
    signal.signal(_sig, _signal_handler)

# Windows has neither signal, so the log-level signals are skipped there.
if hasattr(signal, "SIGUSR1"):
    signal.signal(signal.SIGUSR1, lambda _sig, _frame: _cycle_log_level())
if hasattr(signal, "SIGUSR2"):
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
        log.info("Starting Bambu Lab MCP server (transport: %s, port: %s)", transport, _port)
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
        log.info("Starting Bambu Lab MCP server (transport: %s)", transport)
        try:
            mcp.run(transport=transport)
            log.info("stdin closed: the session that started this server is gone, shutting down")
        finally:
            signalled = sys.exc_info()[0] is not None
            _stdio_teardown()   # also on SIGTERM: the REST API thread is no daemon and would hold us
            if signalled:       # stdin is still open, so its reader thread would hold the exit
                logging.shutdown()
                os._exit(0)
    else:
        _startup()
        log.info("Starting Bambu Lab MCP server (transport: %s)", transport)
        mcp.run(transport=transport)


if __name__ == "__main__":
    main()
