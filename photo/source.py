"""Where a picture comes from. Whatever took it, the rest of the package sees one upright RGB image.

A picture is named by file name only: one this server captured, or one uploaded to it.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
import uuid

import numpy as np
from PIL import Image, ImageOps
from PIL.PngImagePlugin import PngInfo

import public_url

log = logging.getLogger("bambu_mcp." + __name__)

# grey levels: a frame with one BLOCK-pixel square whose mean is this far from the burst's middle value for that
# square moved, or the light changed
MOVED = 8.0
BLOCK = 32
MAX_FRAMES = 16     # per burst
MAX_BURSTS = 3
MAX_TOTAL = 24      # frames times bursts
SETTLE_S = 6.0      # seconds after the light is switched before a burst starts: the camera re-exposes
DARK_FRAMES = 4
FACTS_KEY = "bambu_mcp"
TIME_LIMIT_S = 40   # a client may give up on a tool call after 60
PAIR_TIME_LIMIT_S = 50  # one dark and one lit burst together; a client may give up on a tool call after 60
MAX_PIXELS = 100_000_000


def find(name):
    """The file for a captured or uploaded name, or ValueError."""
    from api_server import _safe_upload_path
    path = public_url.generated_file(str(name))
    if path is None:
        path = _safe_upload_path(str(name))
    if path is None or not path.is_file():
        raise ValueError(f"no file named '{name}' on the server: capture one, or POST it to /api/upload_file_to_host")
    return path


def load(name):
    path = find(name)
    try:
        with Image.open(path) as im:
            if im.width * im.height > MAX_PIXELS:
                raise ValueError(f"'{name}' is over {MAX_PIXELS // 1_000_000} megapixels")
            return ImageOps.exif_transpose(im).convert("RGB")
    except OSError as exc:
        raise ValueError(f"'{name}' is not a picture this server can read") from exc


def facts(name):
    """The facts a picture was saved with, or {} when it has none."""
    path = find(name)
    try:
        with Image.open(path) as im:
            raw = im.info.get(FACTS_KEY) if im.format == "PNG" else None
        value = json.loads(raw) if isinstance(raw, str) else None
    except (OSError, ValueError) as exc:
        log.debug("facts: the picture's facts could not be read: %s", type(exc).__name__)
        return {}
    return value if isinstance(value, dict) else {}


def _square_means(frame):
    """Mean grey of each BLOCK x BLOCK square of one frame, cropped to whole squares from the top left."""
    grey = np.asarray(frame, dtype=np.float32).mean(axis=2)
    h, w = grey.shape
    sh = BLOCK if h >= BLOCK else h
    sw = BLOCK if w >= BLOCK else w
    hh, ww = h - h % sh, w - w % sw
    return grey[:hh, :ww].reshape(hh // sh, sh, ww // sw, sw).mean(axis=(1, 3))


def still(frames):
    """Indices of the frames that did not move: each square against the burst's middle value for that square."""
    if not frames:
        return []
    squares = np.stack([_square_means(f) for f in frames])  # one small grid per frame, never full-size frames at once
    ref = np.median(squares, axis=0)
    keep = [i for i, s in enumerate(squares) if np.abs(s - ref).max() < MOVED]
    return keep or [len(frames) - 1]


def _mean(frames, keep):
    """The mean of the chosen frames, added up one at a time."""
    acc = np.zeros(np.asarray(frames[keep[0]]).shape, dtype=np.float32)
    for i in keep:
        acc += np.asarray(frames[i], dtype=np.float32)
    return acc / len(keep)


def stack(frames):
    """Average the frames that stay still. Returns (image array, how many were kept)."""
    keep = still(frames)
    return _mean(frames, keep), len(keep)


def _save(mean, path, facts_):
    info = PngInfo()
    info.add_text(FACTS_KEY, json.dumps(facts_))
    Image.fromarray(mean.round().astype("uint8")).save(path, pnginfo=info)


def capture(printer, frames, bursts=1, facts=None, stop=None):
    """Average a burst from the printer's camera into one low-noise picture on this server.

    `stop` is the monotonic time to stop taking frames at; None means TIME_LIMIT_S from now.
    """
    from tools.camera import get_snapshot
    shots = []
    if stop is None:
        stop = time.monotonic() + TIME_LIMIT_S
    for i in range(frames * bursts + 1):
        got = get_snapshot(printer, resolution="native", quality=85)
        if got.get("error"):
            return got
        img = Image.open(io.BytesIO(base64.b64decode(got["data_uri"].split(",", 1)[1]))).convert("RGB")
        if i:  # the camera is still adjusting on the first frame
            shots.append(img)
        if time.monotonic() > stop and shots:
            break
    if len({s.size for s in shots}) != 1:
        return {"error": "the camera changed its picture size during the burst, try again"}
    kept = still(shots)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", printer)
    stamp, tag = time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6]
    base = {"camera": "printer", "printer": printer, "frames_averaged": len(kept), "frames_taken": len(shots)}
    base.update(facts or {})
    repeats = []
    if bursts > 1:
        for k in range(bursts):
            group = kept[k::bursts]  # kept frame number p goes to group p % bursts
            if not group:
                continue
            name = f"photo_{safe}-r{k + 1}_{stamp}_{tag}.png"
            _save(_mean(shots, group), public_url.GENERATED_DIR / name, {**base, "frames_averaged": len(group)})
            repeats.append(name)
    mean = _mean(shots, kept)
    name = f"photo_{safe}_{stamp}_{tag}.png"
    path = public_url.GENERATED_DIR / name
    _save(mean, path, {**base, "repeats": repeats})
    return {"photo": name, "url": public_url.generated_url(path), "width": shots[0].width, "height": shots[0].height,
            "frames_averaged": len(kept), "frames_taken": len(shots), "repeats": repeats,
            "still": len(kept) == len(shots),
            "blown_out": round(float((mean.max(axis=2) >= 250).mean()), 3)}


def lit_and_dark(printer, frames, bursts, switch, was_on, facts=None, sleep=time.sleep):
    """One dark picture with the light off, then the lit pictures; the light ends as it was.

    `switch(on)` switches the light. `was_on` is True, False or None (not known).
    """
    target = was_on is not False  # the light state this function leaves
    stop = time.monotonic() + PAIR_TIME_LIMIT_S  # one clock for both bursts
    last = None    # the last value handed to switch
    returned = 0   # switch calls that returned

    def set_light(on):
        nonlocal last, returned
        last = on
        switch(on)
        returned += 1

    def put_back():
        if returned and last != target:
            set_light(target)

    try:
        if was_on is not False:
            set_light(False)
            sleep(SETTLE_S)
        dark = capture(printer, DARK_FRAMES, 1, {**(facts or {}), "light_on": False}, stop=stop)
        if dark.get("error"):
            put_back()
            return dark
        set_light(True)
        sleep(SETTLE_S)
        lit = capture(printer, frames, bursts, {**(facts or {}), "light_on": True, "dark_photo": dark["photo"]},
                      stop=stop)
        if lit.get("error"):
            put_back()
            return lit
        if was_on is False:
            set_light(False)
        return {**lit, "dark_photo": dark["photo"]}
    except BaseException:
        put_back()
        raise
