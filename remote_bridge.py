"""Stdio to HTTP relay for bambu-mcp, used when the plugin points at a server that runs elsewhere.

Reads one JSON-RPC message per line from stdin, POSTs it to the server address, and writes each
JSON-RPC message in the reply to stdout, one per line. It does not read tools or results; it only
relays. Standard library only, Python 3.9 or later. Nothing here writes the token anywhere, and no
request is ever redirected, so the token goes only to the address the user gave.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional, TextIO, Tuple

ENV_URL = "BAMBU_MCP_REMOTE_URL"
ENV_TOKEN = "BAMBU_MCP_REMOTE_TOKEN"
SCHEMES = ("http://", "https://")
SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_HEADER = "MCP-Protocol-Version"
SHUTDOWN_WAIT_S = 5
CLOSE_TIMEOUT_S = 5
NO_ANSWER = "bambu-mcp remote server sent no answer to this request"
NOT_JSON_REPLY = "bambu-mcp remote: the server sent a reply that is not JSON; skipped it"
DUPLICATE_ANSWER = "bambu-mcp remote: the server sent a second answer to one request; dropped it"
BAD_ADDRESS = "bambu-mcp remote: the Server address must start with http:// or https://"
SKIPPED_LINE = "bambu-mcp remote: skipped a stdin line that is not JSON"
SKIPPED_MESSAGE = "bambu-mcp remote: skipped a stdin line that is not a JSON-RPC message"
LOST_SESSION = "bambu-mcp remote: the server forgot this session; reconnecting"
NOTIFIED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
_log = logging.getLogger("bambu_mcp.remote_bridge")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the Authorization header would reach a host the user did not name."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPEN = urllib.request.build_opener(_NoRedirect()).open


def _failure_text(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return (
                f"bambu-mcp remote server refused the token (HTTP {exc.code})."
                " Set the plugin's Server token."
            )
        return f"bambu-mcp remote server answered HTTP {exc.code}"
    return f"bambu-mcp remote server is not reachable: {type(exc).__name__}"


def _new_ctx(msg: dict, relay: bool) -> dict:
    is_request = "method" in msg and "id" in msg
    return {
        "id": msg["id"] if is_request else None,
        "init": msg.get("method") == "initialize",
        "answered": False,
        "relay": relay,
        "session": None,
    }


def _forgot_session(exc: Optional[BaseException], ctx: dict) -> bool:
    return (
        isinstance(exc, urllib.error.HTTPError)
        and exc.code == 404
        and ctx["session"] is not None
        and not ctx["init"]
    )


class Bridge:
    def __init__(
        self,
        url: str,
        token: str,
        out: TextIO,
        err: TextIO,
        opener: Callable[..., Any] = _OPEN,
        timeout: float = 300,
    ) -> None:
        """err is kept for callers. Notes go to the logger bambu_mcp.remote_bridge; main sends them to err."""
        self.url = url
        self.token = token
        self.out = out
        self.err = err
        self.opener = opener
        self.timeout = timeout
        self.initialized = False
        self.session_id: Optional[str] = None
        self.protocol_version: Optional[str] = None
        self._init_msg: Optional[dict] = None
        self._lost = False             # a replay failed: the next message tries it again first
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._recover_lock = threading.Lock()

    def handle(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            _log.warning(SKIPPED_LINE)
            return
        if not isinstance(msg, dict):
            _log.warning(SKIPPED_MESSAGE)
        elif "method" in msg and "id" in msg:
            self._request(msg)
        elif "method" in msg:
            self._post_only(msg, relay=True)
        elif "id" in msg:
            self._post_only(msg, relay=False)
        else:
            _log.warning(SKIPPED_MESSAGE)

    def close(self) -> None:
        try:
            with self._state_lock:
                session = self.session_id
            if not session or not self.url.startswith(SCHEMES):
                return
            req = urllib.request.Request(self.url, headers=self._headers(), method="DELETE")
            self.opener(req, timeout=CLOSE_TIMEOUT_S).close()
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            _log.warning("bambu-mcp remote: could not end the session: %s", type(exc).__name__)

    def _request(self, msg: dict) -> None:
        ctx, exc = self._deliver(msg, relay=True)
        failure = _failure_text(exc) if exc is not None else None
        if failure is None and not ctx["answered"]:
            failure = NO_ANSWER
        if failure is not None:
            if ctx["answered"]:
                _log.warning(failure)
            else:
                error = {"code": -32000, "message": failure}
                self._write({"jsonrpc": "2.0", "id": ctx["id"], "error": error})
                ctx["answered"] = True
        if ctx["init"]:
            self.initialized = True

    def _post_only(self, msg: dict, relay: bool) -> None:
        _ctx, exc = self._deliver(msg, relay)
        if exc is not None:
            _log.warning(_failure_text(exc))

    def _deliver(self, msg: dict, relay: bool) -> Tuple[dict, Optional[BaseException]]:
        """Send msg. A session the server forgot is replayed once and msg retried once."""
        if msg.get("method") == "initialize":
            self._init_msg = msg
        ctx = _new_ctx(msg, relay)
        if self._lost and not ctx["init"]:
            exc = self._recover(None)
            if exc is not None:
                return ctx, exc
        exc = self._send(msg, ctx)
        if _forgot_session(exc, ctx):
            exc = self._recover(ctx["session"])
            if exc is None:
                ctx = _new_ctx(msg, relay)
                exc = self._send(msg, ctx)
        return ctx, exc

    def _recover(self, stale: Optional[str]) -> Optional[BaseException]:
        """Replay the saved initialize once for every request that met the same stale session."""
        with self._recover_lock:
            with self._state_lock:
                current = self.session_id
            if current != stale:
                return None
            if self._init_msg is None:
                return ValueError("no initialize to replay")
            _log.warning(LOST_SESSION)
            with self._state_lock:
                self.session_id = None
                self.protocol_version = None
            exc = self._send(self._init_msg, _new_ctx(self._init_msg, relay=False))
            if exc is None:
                exc = self._send(NOTIFIED, _new_ctx(NOTIFIED, relay=False))
            self._lost = exc is not None
            return exc

    def _send(self, msg: dict, ctx: dict) -> Optional[BaseException]:
        try:
            self._exchange(msg, ctx)
            return None
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc
        except Exception as exc:  # every failure becomes text, never a raise
            return exc

    def _exchange(self, msg: dict, ctx: dict) -> None:
        if not self.url.startswith(SCHEMES):
            raise ValueError("Server address")
        headers = self._headers()
        ctx["session"] = headers.get(SESSION_HEADER)
        data = json.dumps(msg).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
        resp = self.opener(req, timeout=self.timeout)
        try:
            if ctx["init"]:
                sid = resp.headers.get(SESSION_HEADER)
                if sid:
                    with self._state_lock:
                        self.session_id = sid
            if resp.status == 202:
                return
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype.startswith("text/event-stream"):
                self._read_stream(resp, ctx)
            elif ctype.startswith("application/json"):
                self._relay_text(resp.read().decode("utf-8", "replace"), ctx)
        finally:
            resp.close()

    def _read_stream(self, resp: Any, ctx: dict) -> None:
        data: list = []
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(" ") else value)
            elif line == "" and data:
                self._relay_text("\n".join(data), ctx)
                data = []
        if data:
            self._relay_text("\n".join(data), ctx)

    def _relay_text(self, text: str, ctx: dict) -> None:
        text = text.strip()
        if not text:
            return
        try:
            parsed = json.loads(text)
        except ValueError:
            _log.warning(NOT_JSON_REPLY)
            return
        for msg in parsed if isinstance(parsed, list) else [parsed]:
            self._emit(msg, ctx)

    def _emit(self, msg: Any, ctx: dict) -> None:
        if not isinstance(msg, dict):
            return
        answer = ctx["id"] is not None and msg.get("id") == ctx["id"] and ("result" in msg or "error" in msg)
        if answer and ctx["answered"]:
            _log.warning(DUPLICATE_ANSWER)
            return
        if answer:
            ctx["answered"] = True
            result = msg.get("result")
            if ctx["init"] and isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                with self._state_lock:
                    self.protocol_version = result["protocolVersion"]
        if ctx["relay"]:
            self._write(msg)

    def _write(self, msg: dict) -> None:
        with self._write_lock:
            self.out.write(json.dumps(msg) + "\n")
            self.out.flush()

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        with self._state_lock:
            if self.session_id:
                headers[SESSION_HEADER] = self.session_id
            if self.protocol_version:
                headers[PROTOCOL_HEADER] = self.protocol_version
        return headers


def main(environ=None, stdin=None, stdout=None, stderr=None) -> int:
    env = os.environ if environ is None else environ
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    url = (env.get(ENV_URL) or "").strip()
    token = (env.get(ENV_TOKEN) or "").strip()
    sink = logging.StreamHandler(stderr)
    sink.setFormatter(logging.Formatter("%(message)s"))
    _log.addHandler(sink)
    try:
        bridge = Bridge(url, token, stdout, stderr)
        if not url.startswith(SCHEMES):
            _log.warning(BAD_ADDRESS)
        threads: list = []
        for line in stdin:
            if bridge.initialized:
                worker = threading.Thread(target=bridge.handle, args=(line,), daemon=True)
                worker.start()
                threads = [t for t in threads if t.is_alive()] + [worker]
            else:
                bridge.handle(line)
        deadline = time.monotonic() + SHUTDOWN_WAIT_S
        for worker in threads:
            worker.join(max(0.0, deadline - time.monotonic()))
        bridge.close()
        return 0
    finally:
        _log.removeHandler(sink)
