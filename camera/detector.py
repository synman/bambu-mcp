"""Client for the print failure detector, a separate HTTP service.

The service is asked with the address of a picture and fetches that picture itself. So this module holds
one frame in memory under a random one-use key, hands the service the address of that key, and reads the
service's answer. The frame is served by /api/detector_frame in api_server.py.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from pathlib import Path

log = logging.getLogger("bambu_mcp." + __name__)

HOLD_S = 30.0
ASK_TIMEOUT_S = 8.0
MAX_HELD = 8
MAX_ANSWER = 256 * 1024
KEY_BYTES = 16  # token_hex of this many bytes: 32 characters

URL_ENV = "BAMBU_MCP_DETECTOR_URL"
TOKEN_FILE_ENV = "BAMBU_MCP_DETECTOR_TOKEN_FILE"


@dataclasses.dataclass(frozen=True)
class Box:
    confidence: float
    cx: float
    cy: float
    w: float
    h: float  # pixels of the full frame


class DetectorError(Exception):
    """A failed detection. Its text is safe to show and to log."""


_lock = threading.Lock()
_held: dict[str, tuple[float, bytes]] = {}  # key -> (time held, frame); insertion order is age order
_served: set[str] = set()  # keys whose frame the detector fetched in time: only take() adds to it


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ARG002
        return None  # urllib then raises HTTPError for the 3xx: the redirect is never followed


def _address() -> str:
    """The one read of BAMBU_MCP_DETECTOR_URL, trimmed. Empty when unset."""
    return os.environ.get(URL_ENV, "").strip()


def _usable(raw: str) -> bool:
    if not raw.isascii():
        return False
    try:
        parts = urllib.parse.urlsplit(raw)
        host = parts.hostname
    except ValueError as exc:
        log.debug("detector: address does not parse: %s", type(exc).__name__)
        return False
    return parts.scheme in ("http", "https") and bool(host)


def _fail(reason: str) -> DetectorError:
    log.warning("detector: %s", reason)
    return DetectorError(reason)


def _fresh(held_at: float, now: float) -> bool:
    return now - held_at < HOLD_S


def configured() -> bool:
    raw = _address()
    return bool(raw) and _usable(raw)


def hold(jpeg: bytes) -> str:
    with _lock:
        now = time.monotonic()
        for key in [k for k, (held_at, _) in _held.items() if not _fresh(held_at, now)]:
            del _held[key]
        while len(_held) >= MAX_HELD:
            del _held[next(iter(_held))]
        key = secrets.token_hex(KEY_BYTES)
        _held[key] = (now, jpeg)
        return key


def take(key: str) -> bytes | None:
    with _lock:
        entry = _held.pop(key, None)
        if entry is None or not _fresh(entry[0], time.monotonic()):
            return None
        _served.add(key)
        return entry[1]


def held(key: str) -> bool:
    with _lock:
        entry = _held.get(key)
    return entry is not None and _fresh(entry[0], time.monotonic())


def _was_served(key: str) -> bool:
    with _lock:
        return key in _served


def _forget(key: str) -> None:
    with _lock:
        _held.pop(key, None)
        _served.discard(key)


def _token() -> str | None:
    raw = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if not raw:
        return None
    try:
        token = Path(raw).read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as exc:
        log.debug("detector: token file read failed: %s", type(exc).__name__)
        token = ""  # raised below, outside this except, so no chained error can carry file text
    if not token or not token.isascii() or not token.isprintable():
        raise _fail("the detector token file cannot be read")
    return token


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _fail("a detection value is not a number")
    try:
        number = float(value)
    except OverflowError:
        raise _fail("a detection number is not finite") from None
    if not math.isfinite(number):
        raise _fail("a detection number is not finite")
    return number


def _box(entry: object) -> Box:
    if not isinstance(entry, list) or len(entry) != 3:
        raise _fail("a detection has the wrong shape")
    name, confidence, geometry = entry
    if name != "failure":
        raise _fail("a detection is not a failure")
    if not isinstance(geometry, list) or len(geometry) != 4:
        raise _fail("a detection has the wrong shape")
    score = _number(confidence)
    if not 0.0 <= score <= 1.0:
        raise _fail("a detection confidence is outside 0 to 1")
    cx, cy, w, h = (_number(v) for v in geometry)
    if w < 0 or h < 0:
        raise _fail("a detection has a negative width or height")
    return Box(score, cx, cy, w, h)


def _parse(data: bytes) -> list[Box]:
    try:
        answer = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise _fail(f"the detector answer is not JSON ({type(exc).__name__})") from None
    detections = answer.get("detections") if isinstance(answer, dict) else None
    if not isinstance(detections, list):
        raise _fail("the detector answer has no detections list")
    return [_box(entry) for entry in detections]


def _ask(url: str, token: str | None) -> bytes:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=ASK_TIMEOUT_S) as resp:
            status = resp.status
            data = resp.read(MAX_ANSWER + 1) if status == 200 else b""
    except urllib.error.HTTPError as exc:
        raise _fail(f"the detector answered with HTTP {exc.code}") from None
    except (OSError, HTTPException) as exc:
        raise _fail(f"the detector did not answer ({type(exc).__name__})") from None
    if status != 200:
        raise _fail(f"the detector answered with HTTP {status}")
    if len(data) > MAX_ANSWER:
        raise _fail("the detector answer is too long")
    return data


def _detect(jpeg: bytes, frame_base: str) -> list[Box]:
    raw = _address()
    if not raw:
        raise _fail("no detector is set up")
    if not _usable(raw):
        raise _fail("BAMBU_MCP_DETECTOR_URL is not an http address")
    token = _token()
    key = hold(jpeg)
    try:
        picture = frame_base + "/api/detector_frame?key=" + key
        url = raw.rstrip("/") + "/p/?img=" + urllib.parse.quote(picture, safe="")
        data = _ask(url, token)
        if not _was_served(key):
            raise _fail("the detector did not fetch the picture")
        boxes = _parse(data)
        log.info("detector: %d box(es)", len(boxes))
        return boxes
    finally:
        _forget(key)


def detect(jpeg: bytes, frame_base: str) -> list[Box]:
    failure: DetectorError
    try:
        return _detect(jpeg, frame_base)
    except DetectorError as exc:
        log.debug("detector: failure passed on: %s", exc)
        failure = DetectorError(str(exc))  # a fresh error: no cause or context from the inner one
    except Exception as exc:  # no input may leave as another exception type
        failure = _fail(f"the detector call failed ({type(exc).__name__})")
    raise failure  # raised outside every except block, so its context is empty
