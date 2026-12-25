"""admin_gate.py: who may call this server over the network.

The server holds only the SHA-256 of the admin token, in BAMBU_MCP_ADMIN_TOKEN_SHA256. A caller
sends the token itself as `Authorization: Bearer <token>`.

  MCP mount   every tool call needs the token, reads too: they return logs and the printers' addresses.
  REST        every write, and the reads in REST_PRIVATE. Other reads stay open, so a browser can
              show a chart, a camera still or a plate image from a plain link.
  /healthz    open. 200 when the MCP mount and the REST API both answer, 503 when REST does not.

With no hash set the server listens on this machine only, and nothing is gated, as before.
`check_exposure` refuses a wider listen address without a hash.
A refusal is HTTP 403 with no WWW-Authenticate header. A 401 would send a client into OAuth.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re

log = logging.getLogger("bambu_mcp." + __name__)

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
REFUSAL = "This call needs the admin token. Send it as 'Authorization: Bearer <token>'."
# GET routes that return the log, or that write a file on this host.
REST_PRIVATE = frozenset({"/api/dump_log", "/api/upload_file_to_host", "/api/download_file_from_printer"})
_MAX_BODY = 4 * 1024 * 1024


def token_hash() -> str:
    """The configured hash, '' when none is set. A malformed one raises: it must never read as unset."""
    value = os.environ.get("BAMBU_MCP_ADMIN_TOKEN_SHA256", "").strip().lower()
    if value and not re.fullmatch(r"[0-9a-f]{64}", value):
        raise RuntimeError("BAMBU_MCP_ADMIN_TOKEN_SHA256 is set but is not 64 hex characters")
    return value


def check_exposure(host: str) -> None:
    if host not in LOOPBACK and not token_hash():
        raise RuntimeError(f"refusing to listen on {host} without BAMBU_MCP_ADMIN_TOKEN_SHA256")


def allowed(authorization: str | None) -> bool:
    """True when no token is configured, or when this header carries the right one."""
    want = token_hash()
    if not want:
        return True
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return False
    return hmac.compare_digest(hashlib.sha256(token.strip().encode()).hexdigest(), want)


def rest_refusal(method: str, path: str, authorization: str | None) -> str | None:
    """The refusal text for a REST request, or None when it may run."""
    if method in ("GET", "HEAD", "OPTIONS") and path.rstrip("/") not in REST_PRIVATE:
        return None
    if allowed(authorization):
        return None
    log.warning("rest %s %s refused: no valid admin token", method, path)
    return REFUSAL


class McpGate:
    """ASGI layer in front of the MCP mount. Serves /healthz and refuses an unauthorized tool call.

    A body that does not parse, or a batch, counts as a tool call: what cannot be read is refused.
    """

    def __init__(self, app, version: str, rest_ok):
        self.app = app
        self.version = version
        self.rest_ok = rest_ok  # blocking callable: does the REST API answer?

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] == "/healthz":
            up = await asyncio.to_thread(self.rest_ok)
            return await _reply(send, 200 if up else 503, {
                "status": "ok" if up else "error", "rest": "ok" if up else "down", "version": self.version})
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if scope["method"] != "POST" or allowed(headers.get("authorization")):
            return await self.app(scope, receive, send)

        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return None
            body += message.get("body", b"")
            if len(body) > _MAX_BODY:
                return await _reply(send, 413, {"error": "request body too large"})
            if not message.get("more_body"):
                break
        if _is_tool_call(body):
            log.warning("mcp tool call refused: no valid admin token")
            return await _reply(send, 403, {"error": REFUSAL})

        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return await self.app(scope, replay, send)


def _is_tool_call(body: bytes) -> bool:
    try:
        message = json.loads(body)
    except ValueError as exc:
        log.debug("request body is not JSON; treating it as a tool call: %s", type(exc).__name__)
        return True
    return not isinstance(message, dict) or message.get("method") == "tools/call"


async def _reply(send, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
