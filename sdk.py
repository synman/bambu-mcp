"""sdk.py: the one module that knows which major version of the MCP SDK is installed.

Everything else imports the server class, the resource class and the HTTP app builder from here,
so the server runs unchanged on mcp 1.26+ and on mcp 2.x. `add_tool()` is the one way to register a
tool. It wraps the tool in `published()`, which gives every tool the same three things:

  errors   every failure reaches the caller as {"error": "<reason>"}: a refusal text, a dict whose
           message repeats the word Error, and an exception all leave in that one shape. `add_tool()`
           keeps the shape in the structured half of the reply too, not in its text alone;
  overlap  on 2.x a plain function runs on a worker thread, so two calls can overlap. Writes to one
           printer take turns. A stop or a pause never waits for its turn;
  log      one line per call: tool, outcome, milliseconds. Never an argument or an error's text.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import threading
import time
import typing
from pathlib import Path

import logs
from mcp.types import CallToolResult

try:
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
    from mcp.server.fastmcp.resources import FunctionResource
    from mcp.server.fastmcp.utilities.func_metadata import func_metadata
    MCP_MAJOR = 1
    _MemoryBus = object
except ImportError:
    from mcp.server import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.resources import FunctionResource
    from mcp.server.mcpserver.utilities.func_metadata import func_metadata
    from mcp.server.subscriptions import InMemorySubscriptionBus as _MemoryBus
    MCP_MAJOR = 2

__all__ = ["MCP_MAJOR", "SKILLS_DIR", "FunctionResource", "ToolError", "add_tool", "annotation", "http_app",
           "input_schema", "make_server", "published", "push_resource_updated", "server_version", "write_turn"]

# One line per tool call reaches the log even when the server's level is WARNING.
calls = logging.getLogger("bambu_mcp.calls")
calls.setLevel(logging.INFO)

log = logging.getLogger("bambu_mcp.sdk")

# One folder per skill, each with a SKILL.md. A client loads one when it needs it.
SKILLS_DIR = Path(__file__).resolve().parent / "skills"

# These end or hold a print. They must reach the printer while another write is still running.
NEVER_WAIT = frozenset({"stop_print", "pause_print"})

_turns: dict[str, threading.RLock] = {}
_turns_guard = threading.Lock()


def _skills_extension(folder):
    """[extension] when this SDK can serve skills, else [] and one line on stderr saying why.

    A skill folder the SDK rejects raises, so a broken skill never ships.
    """
    try:
        from mcp.extensions.skills.server import Skills
    except ImportError as exc:
        log.warning("skills extension unavailable; skills are readable through get_skill only: %s",
                    type(exc).__name__)
        return []
    return [Skills(folder)]


class _Bus(_MemoryBus):
    """The SDK's subscription bus, plus the event loop its listeners live on.

    Printer updates arrive on a library thread, and a listener may only be called on the server's
    loop. Subscribing happens on that loop, so the bus learns it there. No listener, no loop.
    """

    loop = None

    def subscribe(self, listener):
        self.loop = asyncio.get_running_loop()
        return super().subscribe(listener)


def push_resource_updated(server, uri: str) -> bool:
    """Tell every client listening to `uri` that it changed. Safe from any thread; never waits.

    False when nobody has listened yet. Always False on mcp 1.x: its stateless HTTP mount keeps no
    session to push to, so those clients poll.
    """
    bus = getattr(server, "_subscriptions", None)
    if not isinstance(bus, _Bus) or bus.loop is None or bus.loop.is_closed():
        return False
    from mcp.server.subscriptions import ResourceUpdated
    asyncio.run_coroutine_threadsafe(bus.publish(ResourceUpdated(uri=uri)), bus.loop)
    return True


def make_server(name: str, instructions: str | None = None, version: str = "", skills=None):
    """The server object, reporting `version` and not the SDK's own. `skills` is a folder to serve."""
    extensions = _skills_extension(skills) if skills else []
    if MCP_MAJOR == 1:
        server = _Server(name=name, instructions=instructions)
        if version:
            server._mcp_server.version = version
        return server
    # The SDK logs a refusal's text at INFO, and that text can quote an argument.
    logging.getLogger("mcp.server.mcpserver.server").setLevel(logging.WARNING)
    return _Server(name=name, instructions=instructions, version=version, subscriptions=_Bus(),
                   extensions=extensions)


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


def one_error_shape(result):
    """`result`, or {"error": "<reason>"} when it is a failure in any older shape."""
    if isinstance(result, str) and result.startswith(("Error", "Blocked:")):
        return {"error": result.removeprefix("Error: ")}
    if isinstance(result, dict) and isinstance(result.get("error"), str):
        return result | {"error": result["error"].removeprefix("Error: ")}
    return result


def _or_error(kind):
    """The published return type: what the tool returns, or an error dict."""
    if kind is inspect.Signature.empty or kind is dict or getattr(kind, "__origin__", None) is dict:
        return kind
    return kind | dict


def published(fn, *, read_only: bool):
    """Wrap a tool function for registration. Its name, docstring and parameters are unchanged."""
    name = fn.__name__

    @functools.wraps(fn)
    def call(*args, **kwargs):
        logs.check()
        start = time.monotonic()
        try:
            if read_only:
                result = fn(*args, **kwargs)
            else:
                with write_turn(name, str(kwargs.get("name") or (args[0] if args else ""))):
                    result = fn(*args, **kwargs)
        except Exception as exc:
            calls.error("tool %s failed (%s) ms=%d", name, type(exc).__name__,
                        (time.monotonic() - start) * 1000)
            return {"error": str(exc) or type(exc).__name__}
        result = one_error_shape(result)
        ms = (time.monotonic() - start) * 1000
        if isinstance(result, dict) and result.get("error"):
            calls.warning("tool %s error ms=%d", name, ms)
        else:
            calls.info("tool %s ok ms=%d", name, ms)
        return result

    signature = inspect.signature(fn, eval_str=True)
    signature = signature.replace(return_annotation=_or_error(signature.return_annotation))
    call.__signature__ = signature
    call.__annotations__ = {**{p.name: p.annotation for p in signature.parameters.values()
                               if p.annotation is not inspect.Parameter.empty}}
    if signature.return_annotation is not inspect.Signature.empty:
        call.__annotations__["return"] = signature.return_annotation
    return call


def _is_failure(value) -> bool:
    return isinstance(value, dict) and isinstance(value.get("error"), str) and bool(value["error"])


def _one_reply_shape(call):
    """`call`, or a wrapper that sends a failure in the structured half as it is in the text.

    When a tool may return more than a plain dict, the SDK files every return under "result", a
    failure dict too. The wrapper has the SDK build the reply, then takes a failure out of "result".
    A tool that returns a plain dict needs nothing: the SDK sends it as text only.
    """
    meta = func_metadata(call)
    if not meta.wrap_output:
        return call
    signature = inspect.signature(call, eval_str=True)
    either = typing.TypedDict(f"{call.__name__}Output", {"result": signature.return_annotation, "error": str},
                              total=False)

    @functools.wraps(call)
    def wrapper(*args, **kwargs):
        value = call(*args, **kwargs)
        reply = meta.convert_result(value)
        if MCP_MAJOR == 1:
            content, structured = reply
            return CallToolResult(content=list(content),
                                  structuredContent=structured["result"] if _is_failure(value) else structured)
        if _is_failure(value):
            reply.structured_content = reply.structured_content["result"]
        return reply

    annotated = typing.Annotated[CallToolResult, either]
    wrapper.__signature__ = signature.replace(return_annotation=annotated)
    wrapper.__annotations__ = {**call.__annotations__, "return": annotated}
    return wrapper


def add_tool(server, fn, *, read_only: bool, **options):
    """Register `fn` on `server`: the one way to register a tool, so every failure has one shape.

    The shape holds in the reply's text and in its structured half, whatever the tool returns.
    """
    server.add_tool(_one_reply_shape(published(fn, read_only=read_only)), **options)
