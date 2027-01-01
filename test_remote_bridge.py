"""Tests for remote_bridge.py: the stdio to HTTP relay used when the plugin points at a remote server.

A fake remote runs on 127.0.0.1 with http.server, and each test sets the reply it wants. No real
server or printer is contacted.

Run directly (no pytest needed):  .venv/bin/python3 test_remote_bridge.py
"""

import ast
import contextlib
import io
import json
import logging
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import remote_bridge  # noqa: E402
from remote_bridge import Bridge  # noqa: E402

TOKEN = "tok-SECRET-123"
FALLBACK_STDLIB = {"__future__", "json", "os", "sys", "threading", "time", "urllib", "typing"}
ANSWER = {"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}


class FakeRemote:
    def __init__(self):
        self.seen = []
        self.reply = lambda req: (200, {"Content-Type": "application/json"}, b"")
        remote = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self._serve("POST")

            def do_DELETE(self):
                self._serve("DELETE")

            def _serve(self, method):
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size) if size else b""
                req = {
                    "method": method,
                    "headers": dict(self.headers.items()),
                    "body": json.loads(raw) if raw else None,
                }
                remote.seen.append(req)
                status, headers, body = remote.reply(req)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@contextlib.contextmanager
def remote_server():
    fake = FakeRemote()
    try:
        yield fake
    finally:
        fake.server.shutdown()
        fake.server.server_close()


def _json(payload, status=200, headers=None):
    head = {"Content-Type": "application/json"}
    head.update(headers or {})
    return status, head, json.dumps(payload).encode("utf-8")


def _sse(*payloads):
    body = "".join(f"event: message\ndata: {json.dumps(p)}\n\n" for p in payloads)
    return 200, {"Content-Type": "text/event-stream"}, body.encode("utf-8")


def run(url, lines, token=TOKEN):
    """Feed lines to a Bridge; return (parsed stdout messages, raw stderr). Token never leaks."""
    out, err = io.StringIO(), io.StringIO()
    bridge = Bridge(url, token, out, err, timeout=5)
    for line in lines:
        bridge.handle(line if isinstance(line, str) else json.dumps(line))
    assert TOKEN not in out.getvalue() and TOKEN not in err.getvalue()
    return [json.loads(text) for text in out.getvalue().splitlines()], err.getvalue()


def request(id_, method="tools/list"):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": {}}


def test_a_request_answered_as_json_reaches_stdout_unchanged():
    with remote_server() as fake:
        fake.reply = lambda req: _json(ANSWER)
        msgs, err = run(fake.url, [request(2)])
    assert msgs == [ANSWER] and err == ""


def test_a_request_answered_as_an_event_stream_relays_a_notification_then_the_answer():
    notice = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
    with remote_server() as fake:
        fake.reply = lambda req: _sse(notice, ANSWER)
        msgs, _ = run(fake.url, [request(2)])
    assert msgs == [notice, ANSWER]


def test_a_json_array_reply_relays_each_message():
    other = {"jsonrpc": "2.0", "id": 9, "result": {}}
    with remote_server() as fake:
        fake.reply = lambda req: _json([ANSWER, other])
        msgs, _ = run(fake.url, [request(2)])
    assert msgs == [ANSWER, other]


def test_a_notification_answered_202_writes_nothing():
    with remote_server() as fake:
        fake.reply = lambda req: (202, {}, b"")
        msgs, err = run(fake.url, [{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert msgs == [] and err == ""
    assert fake.seen[0]["method"] == "POST"


def test_a_202_reply_is_never_relayed_even_when_it_carries_a_body():
    stray = {"jsonrpc": "2.0", "method": "notifications/message", "params": {}}
    with remote_server() as fake:
        fake.reply = lambda req: _json(stray, status=202)
        msgs, _ = run(fake.url, [{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert msgs == [], msgs


def test_the_bearer_header_is_sent_only_when_a_token_is_set():
    with remote_server() as fake:
        fake.reply = lambda req: _json(ANSWER)
        run(fake.url, [request(2)], token=TOKEN)
        run(fake.url, [request(2)], token="")
    with_token, without = fake.seen
    assert with_token["headers"].get("Authorization") == "Bearer " + TOKEN
    assert "Authorization" not in without["headers"]


def test_the_session_id_and_protocol_version_from_initialize_ride_on_the_next_post():
    init_reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}

    def reply(req):
        if req["body"]["method"] == "initialize":
            return _json(init_reply, headers={"Mcp-Session-Id": "sess-42"})
        return _json(ANSWER)

    with remote_server() as fake:
        fake.reply = reply
        run(fake.url, [request(1, "initialize"), request(2)])
    first, second = fake.seen
    assert "Mcp-Session-Id" not in first["headers"]
    assert second["headers"].get("Mcp-Session-Id") == "sess-42"
    lowered = {key.lower(): value for key, value in second["headers"].items()}
    assert lowered.get("mcp-protocol-version") == "2025-06-18"


def test_http_401_gives_the_token_error_with_the_request_id_and_never_shows_the_token():
    with remote_server() as fake:
        fake.reply = lambda req: (401, {"Content-Type": "text/plain"}, b"no")
        msgs, err = run(fake.url, [request(5)])
    assert msgs == [
        {"jsonrpc": "2.0", "id": 5, "error": {
            "code": -32000,
            "message": "bambu-mcp remote server refused the token (HTTP 401). Set the plugin's Server token.",
        }}
    ]
    assert err == ""


def test_http_403_gives_the_same_token_error():
    with remote_server() as fake:
        fake.reply = lambda req: (403, {"Content-Type": "text/plain"}, b"no")
        msgs, _ = run(fake.url, [request(5)])
    assert msgs[0]["error"]["message"] == (
        "bambu-mcp remote server refused the token (HTTP 403). Set the plugin's Server token.")


def test_a_second_answer_to_one_request_is_dropped():
    first = {"jsonrpc": "2.0", "id": 7, "result": {"n": 1}}
    second = {"jsonrpc": "2.0", "id": 7, "result": {"n": 2}}
    with remote_server() as fake:
        fake.reply = lambda req: _sse(first, second)
        msgs, _ = run(fake.url, [request(7)])
    assert msgs == [first], msgs


def test_a_replay_that_failed_is_tried_again_by_the_next_request():
    init_reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    state = {"inits": 0, "down": True}

    def reply(req):
        body = req["body"] or {}
        sid = {k.lower(): v for k, v in req["headers"].items()}.get("mcp-session-id")
        if body.get("method") == "initialize":
            state["inits"] += 1
            if state["inits"] == 2 and state["down"]:
                return 503, {}, b"starting"
            return _json(init_reply, headers={"Mcp-Session-Id": "old-sid" if state["inits"] == 1 else "new-sid"})
        if body.get("method") == "notifications/initialized":
            return 202, {}, b""
        if sid != "new-sid":
            return 404, {}, b"gone"
        return _json({"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}})

    with remote_server() as fake:
        fake.reply = reply
        msgs, _ = run(fake.url, [request(1, "initialize"), request(2), request(3)])
    assert [m["id"] for m in msgs] == [1, 2, 3], msgs
    assert msgs[1]["error"]["message"] == "bambu-mcp remote server answered HTTP 503", msgs[1]
    assert msgs[2].get("result") == {"ok": True}, msgs[2]
    assert state["inits"] == 3


def test_http_500_gives_its_error_text():
    with remote_server() as fake:
        fake.reply = lambda req: (500, {"Content-Type": "text/plain"}, b"boom")
        msgs, _ = run(fake.url, [request(6)])
    assert msgs == [
        {"jsonrpc": "2.0", "id": 6, "error": {"code": -32000, "message": "bambu-mcp remote server answered HTTP 500"}}
    ]


def test_a_closed_port_gives_the_not_reachable_error_naming_the_exception_class():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    msgs, _ = run(f"http://127.0.0.1:{port}/mcp", [request(7)])
    assert msgs == [{"jsonrpc": "2.0", "id": 7, "error": {
        "code": -32000, "message": "bambu-mcp remote server is not reachable: URLError"}}]


def test_an_event_stream_that_ends_with_no_answer_gives_the_no_answer_error_exactly_once():
    notice = {"jsonrpc": "2.0", "method": "notifications/message", "params": {}}
    with remote_server() as fake:
        fake.reply = lambda req: _sse(notice)
        msgs, _ = run(fake.url, [request(2)])
    assert msgs == [notice, {"jsonrpc": "2.0", "id": 2, "error": {
        "code": -32000, "message": "bambu-mcp remote server sent no answer to this request"}}]


def test_two_requests_in_flight_the_fast_one_answers_first_and_every_line_parses():
    def reply(req):
        body = req["body"]
        if body.get("method") == "initialize":
            return _json({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}})
        if body.get("method") == "slow":
            time.sleep(1.0)
        return _json({"jsonrpc": "2.0", "id": body["id"], "result": {"method": body["method"]}})

    stdin = io.StringIO("\n".join(json.dumps(m) for m in [
        request(1, "initialize"), request(10, "slow"), request(11, "fast"),
    ]) + "\n")
    stdout, stderr = io.StringIO(), io.StringIO()
    with remote_server() as fake:
        fake.reply = reply
        rc = remote_bridge.main(
            environ={"BAMBU_MCP_REMOTE_URL": fake.url, "BAMBU_MCP_REMOTE_TOKEN": TOKEN},
            stdin=stdin, stdout=stdout, stderr=stderr,
        )
    assert rc == 0
    lines = stdout.getvalue().splitlines()
    parsed = [json.loads(line) for line in lines]
    ids = [m["id"] for m in parsed]
    assert ids.index(11) < ids.index(10) and sorted(ids) == [1, 10, 11], ids
    assert TOKEN not in stdout.getvalue() and TOKEN not in stderr.getvalue()


def test_a_line_that_is_not_json_is_skipped_and_the_next_request_still_answers():
    seen = []

    class Grab(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    logger = logging.getLogger("bambu_mcp.remote_bridge")
    grab = Grab()
    logger.addHandler(grab)
    try:
        with remote_server() as fake:
            fake.reply = lambda req: _json(ANSWER)
            msgs, err = run(fake.url, ["this is not json", request(2)])
    finally:
        logger.removeHandler(grab)
    assert msgs == [ANSWER] and err == ""
    assert any("not JSON" in text for text in seen), seen


def test_an_address_without_an_http_scheme_never_raises_and_answers_not_reachable():
    msgs, _ = run("printers.example.com/mcp", [request(3)])
    assert msgs == [{"jsonrpc": "2.0", "id": 3, "error": {
        "code": -32000, "message": "bambu-mcp remote server is not reachable: ValueError"}}]
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = remote_bridge.main(
        environ={"BAMBU_MCP_REMOTE_URL": "printers.example.com/mcp"},
        stdin=io.StringIO(json.dumps(request(3)) + "\n"), stdout=stdout, stderr=stderr,
    )
    assert rc == 0
    assert "Server address" in stderr.getvalue()
    assert json.loads(stdout.getvalue())["id"] == 3


def test_main_returns_zero_at_end_of_stdin_and_sends_delete_when_a_session_is_held():
    init_reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}

    def reply(req):
        if req["method"] == "DELETE":
            return 200, {}, b""
        if req["body"]["method"] == "initialize":
            return _json(init_reply, headers={"Mcp-Session-Id": "sess-9"})
        return _json(ANSWER)

    stdout, stderr = io.StringIO(), io.StringIO()
    with remote_server() as fake:
        fake.reply = reply
        rc = remote_bridge.main(
            environ={"BAMBU_MCP_REMOTE_URL": fake.url, "BAMBU_MCP_REMOTE_TOKEN": TOKEN},
            stdin=io.StringIO(json.dumps(request(1, "initialize")) + "\n"),
            stdout=stdout, stderr=stderr,
        )
    assert rc == 0
    assert fake.seen[-1]["method"] == "DELETE"
    assert fake.seen[-1]["headers"].get("Mcp-Session-Id") == "sess-9"
    assert TOKEN not in stdout.getvalue() and TOKEN not in stderr.getvalue()


def test_a_redirect_is_never_followed_on_post_or_delete():
    init_reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    with remote_server() as target, remote_server() as first:
        target.reply = lambda req: _json(ANSWER)
        first.reply = lambda req: (302, {"Location": target.url}, b"")
        msgs, _ = run(first.url, [request(2)])
        assert msgs == [{"jsonrpc": "2.0", "id": 2, "error": {
            "code": -32000, "message": "bambu-mcp remote server answered HTTP 302"}}]

        def reply(req):
            if req["method"] == "DELETE":
                return 302, {"Location": target.url}, b""
            return _json(init_reply, headers={"Mcp-Session-Id": "s1"})

        first.reply = reply
        out, err = io.StringIO(), io.StringIO()
        bridge = Bridge(first.url, TOKEN, out, err, timeout=5)
        bridge.handle(json.dumps(request(1, "initialize")))
        bridge.close()
    assert target.seen == [], target.seen


def test_a_forgotten_session_is_replayed_once_and_the_request_retried():
    init_reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    inits = []

    def reply(req):
        body = req["body"] or {}
        sid = {k.lower(): v for k, v in req["headers"].items()}.get("mcp-session-id")
        if body.get("method") == "initialize":
            inits.append(1)
            return _json(init_reply, headers={"Mcp-Session-Id": "new-sid" if len(inits) > 1 else "old-sid"})
        if sid == "old-sid":
            return 404, {}, b"gone"
        if body.get("method") == "notifications/initialized":
            return 202, {}, b""
        return _json({"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}})

    with remote_server() as fake:
        fake.reply = reply
        msgs, err = run(fake.url, [request(1, "initialize"), request(2)])
    assert [m["id"] for m in msgs] == [1, 2] and "result" in msgs[1], msgs
    assert len(inits) == 2 and err == ""
    last = {k.lower(): v for k, v in fake.seen[-1]["headers"].items()}
    assert last.get("mcp-session-id") == "new-sid"


def test_three_requests_in_flight_replay_the_initialize_exactly_once():
    init_reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    inits = []

    def reply(req):
        body = req["body"] or {}
        sid = {k.lower(): v for k, v in req["headers"].items()}.get("mcp-session-id")
        if body.get("method") == "initialize":
            inits.append(1)
            return _json(init_reply, headers={"Mcp-Session-Id": "new-sid" if len(inits) > 1 else "old-sid"})
        if sid == "old-sid":
            time.sleep(0.5)
            return 404, {}, b"gone"
        if body.get("method") == "notifications/initialized":
            return 202, {}, b""
        return _json({"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}})

    stdin = io.StringIO("\n".join(json.dumps(m) for m in [
        request(1, "initialize"), request(10), request(11), request(12),
    ]) + "\n")
    stdout, stderr = io.StringIO(), io.StringIO()
    with remote_server() as fake:
        fake.reply = reply
        rc = remote_bridge.main(
            environ={"BAMBU_MCP_REMOTE_URL": fake.url, "BAMBU_MCP_REMOTE_TOKEN": TOKEN},
            stdin=stdin, stdout=stdout, stderr=stderr,
        )
    assert rc == 0
    ids = sorted(json.loads(line)["id"] for line in stdout.getvalue().splitlines())
    assert ids == [1, 10, 11, 12], ids
    assert len(inits) == 2, len(inits)
    assert TOKEN not in stdout.getvalue() and TOKEN not in stderr.getvalue()


def test_a_404_with_no_session_held_is_answered_as_http_404_with_no_replay():
    with remote_server() as fake:
        fake.reply = lambda req: (404, {}, b"gone")
        msgs, _ = run(fake.url, [request(2)])
    assert msgs == [{"jsonrpc": "2.0", "id": 2, "error": {
        "code": -32000, "message": "bambu-mcp remote server answered HTTP 404"}}]
    assert [req["body"]["method"] for req in fake.seen] == ["tools/list"]


def test_main_leaves_a_call_that_never_answers_after_the_exit_wait_on_a_daemon_thread():
    assert remote_bridge.SHUTDOWN_WAIT_S == 5
    release, posted, workers = threading.Event(), threading.Event(), []

    def opener(req, timeout):
        if json.loads(req.data)["method"] == "initialize":
            raise OSError("no server")
        workers.append(threading.current_thread())
        posted.set()
        release.wait(10)
        raise OSError("late")

    class Stdin:
        """Ends only once the slow call is in flight."""

        def __iter__(self):
            yield json.dumps(request(1, "initialize")) + "\n"
            yield json.dumps(request(2, "slow")) + "\n"
            posted.wait(5)

    real_bridge, done = remote_bridge.Bridge, []
    remote_bridge.Bridge = lambda url, token, out, err: real_bridge(url, token, out, err, opener=opener)
    remote_bridge.SHUTDOWN_WAIT_S = 0.2
    try:
        caller = threading.Thread(daemon=True, target=lambda: done.append(remote_bridge.main(
            environ={"BAMBU_MCP_REMOTE_URL": "http://127.0.0.1:9/mcp"},
            stdin=Stdin(), stdout=io.StringIO(), stderr=io.StringIO(),
        )))
        caller.start()
        caller.join(4)
        assert done == [0], "main waited past the exit wait"
        assert len(workers) == 1 and workers[0].is_alive() and workers[0].daemon
    finally:
        release.set()
        remote_bridge.Bridge = real_bridge
        remote_bridge.SHUTDOWN_WAIT_S = 5


def test_each_line_is_written_whole_then_flushed_before_the_next_write_starts():
    class SlowOut:
        def __init__(self):
            self.steps = []

        def write(self, text):
            self.steps.append(("start", text))
            time.sleep(0.02)
            self.steps.append(("end", text))

        def flush(self):
            self.steps.append(("flush", None))

    out = SlowOut()
    bridge = Bridge("http://127.0.0.1:9/mcp", "", out, io.StringIO())
    writers = [threading.Thread(target=bridge._write, args=({"id": n},)) for n in range(5)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    assert [kind for kind, _ in out.steps] == ["start", "end", "flush"] * 5, out.steps
    whole = [text for kind, text in out.steps if kind == "start"]
    assert sorted(json.loads(text)["id"] for text in whole) == list(range(5))
    assert all(text.endswith("\n") and text.count("\n") == 1 for text in whole)


def test_no_later_line_is_sent_before_the_initialize_is_answered():
    order = []

    def reply(req):
        if req["method"] == "DELETE":
            return 200, {}, b""
        method = req["body"]["method"]
        order.append("got " + method)
        if method == "initialize":
            time.sleep(0.3)
            order.append("answered initialize")
        return _json({"jsonrpc": "2.0", "id": req["body"]["id"], "result": {}})

    lines = [request(1, "initialize"), request(2, "tools/list")]
    with remote_server() as fake:
        fake.reply = reply
        rc = remote_bridge.main(
            environ={"BAMBU_MCP_REMOTE_URL": fake.url},
            stdin=io.StringIO("".join(json.dumps(m) + "\n" for m in lines)),
            stdout=io.StringIO(), stderr=io.StringIO(),
        )
    assert rc == 0
    assert order == ["got initialize", "answered initialize", "got tools/list"], order


def test_remote_bridge_imports_only_the_standard_library():
    tree = ast.parse((ROOT / "remote_bridge.py").read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    allowed = set(getattr(sys, "stdlib_module_names", ())) or FALLBACK_STDLIB
    assert names <= allowed, names - allowed


if __name__ == "__main__":
    import traceback

    failed = 0
    for tname, fn in sorted(globals().items()):
        if tname.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {tname}")
            except Exception:
                failed += 1
                print(f"FAIL {tname}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
