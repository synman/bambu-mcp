"""camera/detector.py against a real local stand-in detector and the real picture route.

The stand-in runs on 127.0.0.1 and fetches the picture address it is given, as the real service does.
The picture side is the real Flask app from api_server._build_app(), served by api_server.bind_api_server
on port 0. The turn tests run bind_api_server with a small stand-in app.

Run directly (no pytest needed):  .venv/bin/python3 test_detector.py
"""

import contextlib
import dataclasses
import io
import json
import logging
import os
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import api_server  # noqa: E402
from camera import detector  # noqa: E402

TOKEN = "tok-test-7f3a"
FRAME = b"\xff\xd8frame"
EMPTY = b'{"detections": []}'
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_PICTURE = api_server.bind_api_server("127.0.0.1", 0, api_server._build_app())
PICTURE_BASE = f"http://127.0.0.1:{_PICTURE.server_port}"
threading.Thread(target=_PICTURE.serve_forever, daemon=True).start()

STATE: dict = {}
ELSEWHERE: list = []  # Authorization headers that reached a second server


def _reset(**values):
    STATE.clear()
    STATE.update(mode="fetch", status=200, answer=EMPTY, hits=0, auth=[], img=[], raw=[], location="", delay=0.0)
    STATE.update(values)
    with detector._lock:
        detector._held.clear()
        detector._served.clear()


def _fetch(url: str, method: str = "GET") -> bytes:
    with _OPENER.open(urllib.request.Request(url, method=method), timeout=5) as resp:
        return resp.read()


class _Stand(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: ARG002
        pass

    def do_GET(self):
        STATE["hits"] += 1
        STATE["auth"].append(self.headers.get("Authorization"))
        STATE["raw"].append(self.raw_requestline.decode("latin-1"))
        mode = STATE["mode"]
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", STATE["location"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "garbage":
            self.wfile.write(b"NOT HTTP AT ALL\r\n\r\n")
            return
        if STATE["delay"]:
            time.sleep(STATE["delay"])
        img = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["img"][0]
        STATE["img"].append(img)
        picture = b""
        if mode == "fetch":
            picture = _fetch(img)
        elif mode == "head":
            _fetch(img, method="HEAD")
        elif mode == "push":
            for _ in range(detector.MAX_HELD):
                detector.hold(b"\xff\xd8newer")
        answer = STATE["answer"](picture) if callable(STATE["answer"]) else STATE["answer"]
        self.send_response(STATE["status"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)


class _Elsewhere(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: ARG002
        pass

    def do_GET(self):
        ELSEWHERE.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.send_header("Content-Length", str(len(EMPTY)))
        self.end_headers()
        self.wfile.write(EMPTY)


def _serve_http(handler) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


_stand, STAND_URL = _serve_http(_Stand)
_elsewhere, ELSEWHERE_URL = _serve_http(_Elsewhere)


def _closed_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


@contextlib.contextmanager
def _env(**values):
    saved = {k: os.environ.get(k) for k in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _on(url: str | None = None, token_file: str | None = None):
    return _env(**{detector.URL_ENV: url or STAND_URL, detector.TOKEN_FILE_ENV: token_file})


@contextlib.contextmanager
def _patched(name: str, value):
    old = getattr(detector, name)
    setattr(detector, name, value)
    try:
        yield
    finally:
        setattr(detector, name, old)


@contextlib.contextmanager
def _logged():
    """Every record of the server's logger tree, as (level, text)."""
    records: list[tuple[int, str]] = []

    class _Keep(logging.Handler):
        def emit(self, record):
            records.append((record.levelno, record.getMessage()))

    handler = _Keep(logging.DEBUG)
    logger = logging.getLogger("bambu_mcp")
    old = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old)


def _ask(answer=EMPTY, mode="fetch", status=200, url=None, token_file=None):
    _reset(mode=mode, answer=answer, status=status)
    with _on(url=url, token_file=token_file):
        return detector.detect(FRAME, PICTURE_BASE)


def _error_of(fn) -> detector.DetectorError:
    try:
        fn()
    except detector.DetectorError as exc:
        return exc
    raise AssertionError("no DetectorError")


def _raises(text: str, fn) -> str:
    exc = _error_of(fn)
    assert text in str(exc), str(exc)
    return str(exc)


def _token_file(data: bytes | str) -> str:
    handle = tempfile.NamedTemporaryFile("wb", delete=False)
    handle.write(data.encode("utf-8") if isinstance(data, str) else data)
    handle.close()
    return handle.name


def _key_of(img: str) -> str:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(img).query)["key"][0]


def _get(base: str, path: str, method: str = "GET", timeout: float = 5.0) -> tuple[int, bytes]:
    try:
        with _OPENER.open(urllib.request.Request(base + path, method=method), timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


# ── settings ─────────────────────────────────────────────────────────────────

def test_configured_reads_the_environment_at_each_call():
    with _env(**{detector.URL_ENV: None}):
        assert not detector.configured()
    with _env(**{detector.URL_ENV: "   "}):
        assert not detector.configured()
    for value in ("http://[::1", "ftp://127.0.0.1:1", "http://", "http://exämple.test", "https-less"):
        with _env(**{detector.URL_ENV: value}):
            assert not detector.configured(), value
    with _env(**{detector.URL_ENV: STAND_URL}):
        assert detector.configured()
    with _env(**{detector.URL_ENV: "https://detector.example.test"}):
        assert detector.configured()


def test_not_configured_raises_before_anything_is_held():
    _reset()
    for value in (None, "   "):
        with _env(**{detector.URL_ENV: value}):
            _raises("no detector is set up", lambda: detector.detect(FRAME, PICTURE_BASE))
    assert not detector._held


def test_unusable_address_raises():
    _reset()
    for value in ("ftp://127.0.0.1:1", "http://", "http://[::1", "http://exämple.test", "http://h.example.test/é"):
        with _on(url=value):
            _raises("is not an http address", lambda: detector.detect(FRAME, PICTURE_BASE))
    assert STATE["hits"] == 0


def test_base_address_ending_in_a_slash_is_joined_once():
    _ask(url=STAND_URL + "/")
    assert STATE["raw"][0].startswith("GET /p/?img="), STATE["raw"][0]


def test_picture_address_is_percent_encoded_in_the_ask():
    _ask()
    raw = STATE["raw"][0]
    assert "img=http%3A%2F%2F127.0.0.1" in raw, raw
    assert "img=http://" not in raw


def test_unreadable_or_empty_token_file_raises_and_asks_nothing():
    missing = os.path.join(tempfile.gettempdir(), "no-such-detector-token-file")
    empty = _token_file("  \n")
    binary = _token_file(b"\xff\xfe\x00")
    try:
        for path in (missing, empty, binary):
            _reset()
            _raises("the detector token file cannot be read", lambda p=path: _ask(token_file=p))
            assert STATE["hits"] == 0
    finally:
        os.unlink(empty)
        os.unlink(binary)


# ── the store ────────────────────────────────────────────────────────────────

def test_hold_drops_frames_older_than_hold_s_and_a_late_frame_is_not_held():
    _reset()
    with _patched("HOLD_S", 0.2):
        old = detector.hold(b"a")
        time.sleep(0.3)
        assert old in detector._held  # still in the store, and late
        assert not detector.held(old)
        new = detector.hold(b"b")
        assert old not in detector._held
        assert detector.take(old) is None
        assert detector.take(new) == b"b"


def test_hold_evicts_the_oldest_beyond_max_held_and_keys_are_32_hex():
    _reset()
    keys = [detector.hold(bytes([i])) for i in range(detector.MAX_HELD + 1)]
    assert all(len(k) == 32 and int(k, 16) >= 0 for k in keys)
    assert len(detector._held) == detector.MAX_HELD
    assert keys[0] not in detector._held
    assert detector.take(keys[0]) is None
    assert detector.take(keys[-1]) == bytes([detector.MAX_HELD])


def test_take_within_hold_s_gives_the_frame_once_and_records_it_served():
    _reset()
    key = detector.hold(b"x")
    assert detector.take(key) == b"x"
    assert key in detector._served
    assert key not in detector._held
    assert detector.take(key) is None


def test_take_late_gives_none_and_records_nothing():
    _reset()
    with _patched("HOLD_S", 0.2):
        key = detector.hold(b"x")
        time.sleep(0.3)
        assert detector.take(key) is None
        assert key not in detector._served


def test_take_unknown_key_records_nothing():
    _reset()
    assert detector.take("no-such-key") is None
    assert "no-such-key" not in detector._served


def test_held_changes_nothing():
    _reset()
    key = detector.hold(b"y")
    assert detector.held(key) and detector.held(key)
    assert not detector.held("no-such-key")
    assert key not in detector._served
    assert detector.take(key) == b"y"


def test_box_cannot_be_changed():
    box = detector.Box(0.5, 1.0, 2.0, 3.0, 4.0)
    try:
        box.confidence = 0.9
    except dataclasses.FrozenInstanceError:
        return
    raise AssertionError("Box accepted a change")


def test_detect_leaves_no_frame_and_no_record_whatever_the_ending():
    endings = ({}, {"status": 500}, {"mode": "head"}, {"answer": b"nope"}, {"mode": "garbage"})
    for kwargs in endings:
        try:
            _ask(**kwargs)
        except detector.DetectorError:
            pass
        assert not detector._held and not detector._served, kwargs


# ── the ask ──────────────────────────────────────────────────────────────────

def test_token_is_sent_from_the_file_and_never_logged_or_echoed():
    path = _token_file(f"{TOKEN}\n")
    try:
        with _logged() as records:
            _ask(token_file=path)
            text = _raises("HTTP 500", lambda: _ask(status=500, token_file=path))
    finally:
        os.unlink(path)
    assert STATE["auth"] == [f"Bearer {TOKEN}"]
    assert records and all(TOKEN not in text_ for _, text_ in records), records
    assert TOKEN not in text


def test_a_token_that_would_break_the_header_raises_a_clean_detector_error():
    for token in ("abc\ndef-secret", "tök-é-secret"):
        path = _token_file(token.encode("utf-8"))
        try:
            exc = _error_of(lambda p=path: _ask(token_file=p))
        finally:
            os.unlink(path)
        assert str(exc) == "the detector token file cannot be read"
        assert exc.__cause__ is None and exc.__context__ is None
        assert "secret" not in "".join(traceback.format_exception(exc))


def test_no_token_file_sends_no_header():
    _ask()
    assert STATE["auth"] == [None]


def test_key_is_in_no_log_line_of_any_logger_at_any_level():
    with _logged() as records:
        _ask()
        key = _key_of(STATE["img"][0])
        _raises("did not fetch the picture", lambda: _ask(mode="head"))
    lines = [text for _, text in records]
    assert any("GET /api/detector_frame?key=<redacted>" in line for line in lines), lines
    assert any("HEAD /api/detector_frame?key=<redacted>" in line for line in lines), lines
    assert all(key not in line for line in lines), lines


def test_a_failure_logs_a_warning():
    with _logged() as records:
        _raises("HTTP 500", lambda: _ask(status=500))
    assert any(level == logging.WARNING for level, _ in records), records


def test_redirect_is_never_followed_so_the_token_goes_nowhere_else():
    path = _token_file(TOKEN)
    try:
        _reset(mode="redirect", location=ELSEWHERE_URL + "/elsewhere")
        with _on(token_file=path):
            _raises("HTTP 302", lambda: detector.detect(FRAME, PICTURE_BASE))
    finally:
        os.unlink(path)
    assert ELSEWHERE == []


def test_environment_proxy_settings_are_ignored():
    closed = _closed_url()
    with _env(HTTP_PROXY=closed, http_proxy=closed):
        assert _ask() == []
    assert STATE["hits"] == 1


def test_refused_connection_raises_a_plain_reason():
    text = _raises("did not answer", lambda: _ask(url=_closed_url()))
    assert "127.0.0.1" not in text


def test_timeout_raises_did_not_answer():
    with _patched("ASK_TIMEOUT_S", 0.2):
        _raises("did not answer", lambda: _ask_with_delay(1.0))


def _ask_with_delay(delay: float):
    _reset(delay=delay)
    with _on():
        return detector.detect(FRAME, PICTURE_BASE)


def test_non_200_answer_raises_including_a_2xx_that_is_not_200():
    _raises("HTTP 500", lambda: _ask(status=500))
    _raises("HTTP 204", lambda: _ask(status=204))


def test_broken_http_answer_raises_did_not_answer():
    _raises("did not answer", lambda: _ask(mode="garbage"))


def test_answer_longer_than_max_answer_raises():
    with _patched("MAX_ANSWER", 16):
        _raises("too long", lambda: _ask(answer=EMPTY + b" " * 32))


def test_answer_that_is_not_json_raises():
    for answer in (b"nope", b"\xff\xfe", b"[" * 200000):
        _raises("not JSON", lambda a=answer: _ask(answer=a))


def test_answer_that_is_not_an_object_raises():
    for answer in (b"[]", b'"x"', b"5", b"null"):
        _raises("no detections list", lambda a=answer: _ask(answer=a))


def test_answer_without_a_detections_list_raises():
    for answer in (b'{"x": 1}', b'{"detections": 3}', b'{"detections": null}'):
        _raises("no detections list", lambda a=answer: _ask(answer=a))


BAD_ENTRIES = [
    ('["failure", 0.5]', "wrong shape"),
    ('["failure", 0.5, [1, 2, 3]]', "wrong shape"),
    ("5", "wrong shape"),
    ("null", "wrong shape"),
    ('["failure", 0.5, 5]', "wrong shape"),
    ('["failure", 0.5, null]', "wrong shape"),
    ('["person", 0.5, [1, 2, 3, 4]]', "not a failure"),
    ('["failure", true, [1, 2, 3, 4]]', "not a number"),
    ('["failure", "0.5", [1, 2, 3, 4]]', "not a number"),
    ('["failure", 0.5, [true, 2, 3, 4]]', "not a number"),
    ('["failure", 1.5, [1, 2, 3, 4]]', "outside 0 to 1"),
    ('["failure", -0.1, [1, 2, 3, 4]]', "outside 0 to 1"),
    ('["failure", 0.5, [1, 2, -3, 4]]', "negative width"),
    ('["failure", 0.5, [1, 2, 3, -4]]', "negative width"),
    ('["failure", NaN, [1, 2, 3, 4]]', "not finite"),
    ('["failure", 0.5, [Infinity, 2, 3, 4]]', "not finite"),
    ('["failure", 0.5, [1, 2, 3, ' + "9" * 400 + "]]", "not finite"),
]


def test_a_bad_entry_fails_the_whole_answer():
    for entry, text in BAD_ENTRIES:
        _raises(text, lambda e=entry: _ask(answer=('{"detections": [' + e + "]}").encode()))
    valid = '["failure", 0.5, [1, 2, 3, 4]]'
    bad = '["failure", 0.5, [1, 2]]'
    _raises("wrong shape", lambda: _ask(answer=('{"detections": [' + valid + ", " + bad + "]}").encode()))


def test_good_answer_returns_its_boxes_and_empty_is_no_boxes():
    answer = b'{"detections": [["failure", 0.62, [10, 20, 30, 40]], ["failure", 1, [0, 0, 0, 0]]]}'
    assert _ask(answer=answer) == [
        detector.Box(0.62, 10.0, 20.0, 30.0, 40.0),
        detector.Box(1.0, 0.0, 0.0, 0.0, 0.0),
    ]
    assert _ask() == []


def test_a_head_is_not_a_fetch():
    _raises("did not fetch the picture", lambda: _ask(mode="head"))


def test_frame_pushed_out_before_the_fetch_is_not_a_fetch():
    _raises("did not fetch the picture", lambda: _ask(mode="push"))


# ── the picture route ────────────────────────────────────────────────────────

def test_unknown_key_answers_404_on_get_and_head():
    _reset()
    assert _get(PICTURE_BASE, f"{api_server.DETECTOR_FRAME_ROUTE}?key=nope")[0] == 404
    assert _get(PICTURE_BASE, f"{api_server.DETECTOR_FRAME_ROUTE}?key=nope", method="HEAD")[0] == 404


def test_held_frame_answers_with_its_two_headers_and_one_get_takes_it():
    _reset()
    jpeg = b"\xff\xd8held"
    key = detector.hold(jpeg)
    path = f"{api_server.DETECTOR_FRAME_ROUTE}?key={key}"
    with _OPENER.open(urllib.request.Request(PICTURE_BASE + path, method="HEAD"), timeout=5) as resp:
        assert resp.status == 200 and resp.read() == b""
        assert resp.headers["Content-Type"] == "image/jpeg" and resp.headers["Cache-Control"] == "no-store"
    assert key not in detector._served and detector.held(key)
    with _OPENER.open(PICTURE_BASE + path, timeout=5) as resp:
        assert resp.status == 200 and resp.read() == jpeg
        assert resp.headers["Content-Type"] == "image/jpeg" and resp.headers["Cache-Control"] == "no-store"
    assert _get(PICTURE_BASE, path)[0] == 404


def test_concurrent_detects_each_get_their_own_boxes():
    _reset(answer=lambda picture: json.dumps(
        {"detections": [["failure", 0.5, [float(picture[2:].decode()), 0, 1, 1]]]}).encode())
    results: dict[int, list] = {}

    def run(i: int):
        results[i] = detector.detect(b"\xff\xd8" + str(i).encode(), PICTURE_BASE)

    threads = [threading.Thread(target=run, args=(i,)) for i in (11, 22)]
    with _on():
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    assert results[11][0].cx == 11.0 and results[22][0].cx == 22.0, results


# ── the turn server ──────────────────────────────────────────────────────────

def _reply(start_response, status: str, body: bytes):
    start_response(status, [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
    return [body]


class _Rest:
    """A stand-in app. Its routes show the turn: /a and /b record when they run, /hang waits for release."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.events: list[tuple[str, str]] = []
        self.active = 0
        self.peak = 0
        self.guard = threading.Lock()
        self.calls = 0

    def __call__(self, environ, start_response):
        self.calls += 1
        path = environ["PATH_INFO"]
        if path == api_server.DETECTOR_FRAME_ROUTE:
            return _reply(start_response, "200 OK", b"frame")
        if path == "/hang":
            self.entered.set()
            self.release.wait(10)
            return _reply(start_response, "200 OK", b"hang")
        if path in ("/a", "/b"):
            with self.guard:
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.events.append(("in", path))
            time.sleep(0.2)
            with self.guard:
                self.active -= 1
                self.events.append(("out", path))
            return _reply(start_response, "200 OK", b"ab")
        if path == "/boom":
            raise RuntimeError("the app failed before its answer")
        if path == "/half":
            start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", "100")])

            def halfway():
                yield b"part"
                raise RuntimeError("the body failed halfway")
            return halfway()
        if path == "/big":
            start_response("200 OK", [("Content-Type", "application/octet-stream")])

            def big():
                for _ in range(200):
                    yield b"x" * 65536
            return big()
        return _reply(start_response, "200 OK", b"ok")


@contextlib.contextmanager
def _rest():
    app = _Rest()
    server = api_server.bind_api_server("127.0.0.1", 0, app)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        yield app, f"http://127.0.0.1:{server.server_port}", server
    finally:
        app.release.set()
        server.shutdown()
        server.server_close()


def test_frame_route_answers_while_another_route_hangs():
    with _rest() as (app, base, _server):
        hung = threading.Thread(target=_get, args=(base, "/hang"), daemon=True)
        hung.start()
        assert app.entered.wait(5), "the hanging request never reached the app"
        assert _get(base, api_server.DETECTOR_FRAME_ROUTE, timeout=2) == (200, b"frame")
        assert _get(base, api_server.DETECTOR_FRAME_ROUTE, method="HEAD", timeout=2)[0] == 200
        app.release.set()
        hung.join(5)


def test_two_other_routes_never_overlap_and_the_second_runs_after_the_first():
    with _rest() as (app, base, _server):
        threads = [threading.Thread(target=_get, args=(base, p), daemon=True) for p in ("/a", "/b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    assert app.peak == 1, app.events
    assert [kind for kind, _ in app.events] == ["in", "out", "in", "out"], app.events
    assert app.events[0][1] == app.events[1][1] and app.events[2][1] == app.events[3][1], app.events


def test_turn_comes_back_after_a_whole_answer():
    with _rest() as (_app, base, _server):
        assert _get(base, "/a") == (200, b"ab")
        assert _get(base, "/ok", timeout=5) == (200, b"ok")


def test_turn_comes_back_after_the_app_raised():
    with _rest() as (_app, base, _server):
        assert _get(base, "/boom")[0] == 500
        assert _get(base, "/ok", timeout=5) == (200, b"ok")


def test_turn_comes_back_after_the_body_raised_halfway():
    with _rest() as (_app, base, _server):
        try:
            _get(base, "/half")
        except Exception:  # the client sees the cut body as an error; only the turn matters here
            pass
        assert _get(base, "/ok", timeout=5) == (200, b"ok")


def test_turn_comes_back_after_the_client_went_away_halfway():
    with _rest() as (_app, base, _server):
        req = urllib.request.Request(base + "/big")
        with _OPENER.open(req, timeout=5) as resp:
            resp.read(1000)
        assert _get(base, "/ok", timeout=5) == (200, b"ok")


def test_a_silent_client_blocks_nobody():
    with _rest() as (_app, base, _server):
        port = int(base.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port)):
            assert _get(base, "/ok", timeout=2) == (200, b"ok")


def test_stop_returns_at_once_with_one_hanging_request():
    with _rest() as (app, base, server):
        hung = threading.Thread(target=_get, args=(base, "/hang"), daemon=True)
        hung.start()
        assert app.entered.wait(5)
        started = time.monotonic()
        server.shutdown()
        server.server_close()
        elapsed = time.monotonic() - started
        app.release.set()
        hung.join(5)
        assert elapsed < 2, elapsed
        assert server.daemon_threads


# ── the log lines, the errors, the refusals and the wiring ───────────────────

KEY = "0123456789abcdef0123456789abcdef"


def _raw(server, data: bytes) -> bytes:
    """Send raw bytes on one connection and read the answer until the server closes it."""
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as sock:
        sock.sendall(data)
        chunks = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


def test_key_is_redacted_in_the_log_of_a_request_line_that_parses():
    with _logged() as records:
        reply = _raw(_PICTURE, f"GET /api/detector_frame?key={KEY} HTTP/1.1\r\n\r\n".encode())
        _raw(_PICTURE, b"GET /nope?key=visible HTTP/1.1\r\n\r\n")
    texts = [text for _, text in records]
    assert b" 404 " in reply[:20], reply[:40]  # an unknown key: refused, and the key is not logged
    assert any('"GET /api/detector_frame?key=<redacted> HTTP/1.1"' in t for t in texts), texts
    assert any("key=visible" in t for t in texts), texts  # another route's line stays as it is
    assert all(KEY not in t for t in texts), texts


def test_key_is_redacted_in_the_log_of_a_request_line_that_does_not_parse():
    with _logged() as records:
        reply = _raw(_PICTURE, f"/api/detector_frame?key={KEY}\r\n\r\n".encode())
    texts = [text for _, text in records]
    assert b"Error code: 400" in reply, reply[:80]  # a request line with no version is answered with no status line
    assert any("Bad request syntax" in t and "key=<redacted>" in t for t in texts), texts
    assert all(KEY not in t for t in texts), texts


def test_a_detector_error_has_no_cause_and_no_context_for_any_inner_error():
    inner_errors = {
        "http status": lambda: _ask(status=500),
        "refused connection": lambda: _ask(url=_closed_url()),
        "broken JSON": lambda: _ask(answer=b"nope"),
        "too deep JSON": lambda: _ask(answer=b"[" * 200000),
    }
    for kind, fn in inner_errors.items():
        exc = _error_of(fn)
        assert exc.__cause__ is None and exc.__context__ is None, kind
        assert "127.0.0.1" not in "".join(traceback.format_exception(exc)), kind


def test_an_unexpected_error_leaves_as_a_detector_error_that_names_only_its_type():
    def leaky(url, token):  # noqa: ARG001
        raise KeyError("leak-secret-xyz " + url)

    _reset()
    with _patched("_ask", leaky), _on():
        exc = _error_of(lambda: detector.detect(FRAME, PICTURE_BASE))
    assert str(exc) == "the detector call failed (KeyError)", str(exc)
    assert exc.__cause__ is None and exc.__context__ is None


def test_a_request_line_over_65536_bytes_is_refused_before_the_app():
    with _rest() as (app, base, server), contextlib.redirect_stderr(io.StringIO()) as err:
        reply = _raw(server, b"GET /" + b"a" * 65532)  # 65537 bytes with no line end
        assert reply.startswith(b"HTTP/1.0 414"), reply[:40]
        assert app.calls == 0
        assert _get(base, "/ok") == (200, b"ok")
        assert app.calls == 1
    assert "Traceback" not in err.getvalue(), err.getvalue()


def test_a_request_line_that_does_not_parse_is_refused_before_the_app():
    with _rest() as (app, base, server), contextlib.redirect_stderr(io.StringIO()) as err:
        reply = _raw(server, b"NOT A VALID REQUEST LINE\r\n\r\n")
        assert b"Error code: 400" in reply, reply[:80]
        assert app.calls == 0
        assert _get(base, "/ok") == (200, b"ok")
        assert app.calls == 1
    assert "Traceback" not in err.getvalue(), err.getvalue()


def test_start_serves_through_bind_api_server():
    bound = []
    real = api_server.bind_api_server

    def recording(host, port, app):
        bound.append(host)
        return real(host, port, app)

    api_server.bind_api_server = recording
    try:
        api_server.start()
    finally:
        api_server.bind_api_server = real
        api_server.stop()
    assert bound == ["0.0.0.0"], bound


def test_a_percent_encoded_frame_route_is_redacted_in_the_log_too():
    with _logged() as records:
        reply = _raw(_PICTURE, f"GET /api/detector%5Fframe?key={KEY} HTTP/1.1\r\n\r\n".encode())
        _raw(_PICTURE, f"/api/detector%5Fframe?key={KEY}\r\n\r\n".encode())
    texts = [text for _, text in records]
    assert b" 404 " in reply[:20], reply[:40]  # the encoded path reaches the frame route, and is refused
    assert any('"GET /api/detector%5Fframe?key=<redacted> HTTP/1.1"' in t for t in texts), texts
    assert any("Bad request syntax" in t and "key=<redacted>" in t for t in texts), texts
    assert all(KEY not in t for t in texts), texts


def test_an_app_that_raises_before_its_answer_has_its_traceback_in_our_log_and_not_on_stderr():
    with _rest() as (_app, base, _server), contextlib.redirect_stderr(io.StringIO()) as err, _logged() as records:
        assert _get(base, "/boom")[0] == 500
    logged = "\n".join(text for _, text in records)
    assert "RuntimeError: the app failed before its answer" in logged, logged
    assert "wsgiref stderr" in logged, logged
    assert "RuntimeError" not in err.getvalue(), err.getvalue()


def test_a_body_that_raises_halfway_has_its_traceback_in_our_log_and_not_on_stderr():
    with _rest() as (_app, base, _server), contextlib.redirect_stderr(io.StringIO()) as err, _logged() as records:
        try:
            _get(base, "/half")
        except Exception:  # the client sees the cut body as an error; the log is what this checks
            pass
    logged = "\n".join(text for _, text in records)
    assert "RuntimeError: the body failed halfway" in logged, logged
    assert "RuntimeError" not in err.getvalue(), err.getvalue()


def _root_text(name: str) -> str:
    return (Path(__file__).resolve().parent / name).read_text(encoding="utf-8")


def test_the_example_sets_up_the_detector_the_readme_names():
    example = _root_text("deploy/compose.example.yaml")
    head, service = example.split("\n  detector:\n")
    service, secrets = service.split("\nsecrets:\n")
    image = re.search(r"^    image: (\S+@sha256:[0-9a-f]{64})$", service, re.M).group(1)
    assert f"`{image}`" in _root_text("README.md"), "the README names another image"
    asked = re.search(r"BAMBU_MCP_DETECTOR_URL: http://127\.0\.0\.1:(\d+)$", head, re.M).group(1)
    assert f'- "127.0.0.1:{asked}:3333"' in service, "the two addresses do not agree"
    assert "http://127.0.0.1:3333/hc/" in service and "== 'ok' else 1" in service, "the health check reads no body"
    assert "ML_API_TOKEN: ${BAMBU_MCP_DETECTOR_TOKEN:?" in service, "the token is not taken from the shell"
    assert "BAMBU_MCP_DETECTOR_TOKEN_FILE: /run/secrets/detector_token" in head and "\n      - detector_token\n" in head
    assert secrets.rstrip().endswith("detector_token:\n    environment: BAMBU_MCP_DETECTOR_TOKEN"), secrets


def test_the_readme_names_every_state_and_reason_of_the_watch():
    from camera import failure_watch
    part = _root_text("README.md").split("### The states")[1].split("### ")[0]
    for word in failure_watch.IDLE_REASONS | failure_watch.MISS_REASONS | failure_watch.WATCHING | {
            "not_watching", "waiting", "stale"}:
        assert f"`{word}`" in part, word


if __name__ == "__main__":
    import traceback as _tb

    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception:
                failed += 1
                print(f"FAIL {name}")
                _tb.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
