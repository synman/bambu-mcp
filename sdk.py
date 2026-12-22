"""sdk.py: the one module that knows which major version of the MCP SDK is installed.

Everything else imports the server class, the resource class and the HTTP app builder from here,
so the server runs unchanged on mcp 1.26+ and on mcp 2.x. `published()` is the wrapper every tool
is registered through. It does the three things the move to 2.x needs:

  errors   on 2.x only ToolError text reaches the model, so any other exception becomes one;
  overlap  on 2.x a plain function runs on a worker thread, so two calls can overlap. Writes to one
           printer take turns. A stop or a pause never waits for its turn;
  log      one line per call: tool, outcome, milliseconds. Never an argument or an error's text.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import threading
import time

try:
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
    from mcp.server.fastmcp.resources import FunctionResource
    MCP_MAJOR = 1
except ImportError:
    from mcp.server import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.resources import FunctionResource
    MCP_MAJOR = 2

__all__ = ["MCP_MAJOR", "FunctionResource", "ToolError", "annotation", "http_app", "input_schema",
           "make_server", "published", "server_version", "write_turn"]

calls = logging.getLogger("bambu-mcp.calls")

# These end or hold a print. They must reach the printer while another write is still running.
NEVER_WAIT = frozenset({"stop_print", "pause_print"})

_turns: dict[str, threading.RLock] = {}
_turns_guard = threading.Lock()


def make_server(name: str, instructions: str | None = None, version: str = ""):
    """The server object, reporting `version` and not the SDK's own."""
    if MCP_MAJOR == 1:
        server = _Server(name=name, instructions=instructions)
        if version:
            server._mcp_server.version = version
        return server
    # The SDK logs a refusal's text at INFO, and that text can quote an argument.
    logging.getLogger("mcp.server.mcpserver.server").setLevel(logging.WARNING)
    return _Server(name=name, instructions=instructions, version=version, subscriptions=False)


def _either(obj, new: str, old: str):
    for attr in (new, old):
        if hasattr(obj, attr):
            return getattr(obj, attr)
    raise AttributeError(f"{type(obj).__name__} has neither {new!r} nor {old!r}")


def server_version(server) -> str:
    return _either(server, "_lowlevel_server", "_mcp_server").version


def input_schema(tool) -> dict:
    return _either(tool, "input_schema", "inputSchema")


def annotation(tool, hint: str):
    """One of read_only, destructive, idempotent or open_world, from a listed tool."""
    head, *rest = hint.split("_")
    return _either(tool.annotations, f"{hint}_hint", head + "".join(w.title() for w in rest) + "Hint")


def http_app(server, *, host: str, port: int, security=None):
    """The streamable HTTP app at /mcp, with no protocol sessions."""
    if MCP_MAJOR == 1:
        server.settings.host, server.settings.port = host, port
        server.settings.stateless_http = True
        if security is not None:
            server.settings.transport_security = security
        return server.streamable_http_app()
    return server.streamable_http_app(stateless_http=True, host=host, transport_security=security)


@contextlib.contextmanager
def write_turn(tool: str, printer: str):
    """Hold this printer's turn for one write. Tools in NEVER_WAIT go straight through."""
    if tool in NEVER_WAIT:
        yield
        return
    with _turns_guard:
        turn = _turns.setdefault(printer, threading.RLock())
    with turn:
        yield


def _failed(result) -> bool:
    if isinstance(result, dict):
        return bool(result.get("error"))
    return isinstance(result, str) and result.startswith("Error")


def published(fn, *, read_only: bool):
    """Wrap a tool function for registration; its name, docstring and signature are unchanged."""
    name = fn.__name__

    @functools.wraps(fn)
    def call(*args, **kwargs):
        start = time.monotonic()
        try:
            if read_only:
                result = fn(*args, **kwargs)
            else:
                with write_turn(name, str(kwargs.get("name") or (args[0] if args else ""))):
                    result = fn(*args, **kwargs)
        except ToolError:
            calls.warning("tool %s refused ms=%d", name, (time.monotonic() - start) * 1000)
            raise
        except Exception as exc:
            calls.error("tool %s failed (%s) ms=%d", name, type(exc).__name__,
                        (time.monotonic() - start) * 1000)
            raise ToolError(str(exc)) from exc
        ms = (time.monotonic() - start) * 1000
        if _failed(result):
            calls.warning("tool %s error ms=%d", name, ms)
        else:
            calls.info("tool %s ok ms=%d", name, ms)
        return result

    return call
