"""Where a picture comes from. Whatever took it, the rest of the package sees one upright RGB image.

A picture is named by file name only: one this server captured, or one uploaded to it.
"""

from __future__ import annotations

import base64
import io
import re
import time
import uuid

import numpy as np
from PIL import Image, ImageOps

import public_url

MOVED = 8.0         # grey levels: a frame this far from the last one was taken while something moved
MAX_FRAMES = 16
TIME_LIMIT_S = 40   # a client may give up on a tool call after 60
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


def stack(frames):
    """Average the frames that match the last one. Returns (image array, how many were kept)."""
    a = np.stack([np.asarray(f, dtype=np.float32) for f in frames])
    grey = a.mean(axis=3)
    keep = [i for i, g in enumerate(grey) if np.abs(g - grey[-1]).mean() < MOVED]
    return a[keep].mean(axis=0), len(keep)


def capture(printer, frames):
    """Average a burst from the printer's camera into one low-noise picture on this server."""
    from tools.camera import get_snapshot
    shots, stop = [], time.monotonic() + TIME_LIMIT_S
    for i in range(frames + 1):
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
    mean, kept = stack(shots)
    name = f"photo_{re.sub(r'[^A-Za-z0-9_-]', '_', printer)}_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}.png"
    path = public_url.GENERATED_DIR / name
    Image.fromarray(mean.round().astype("uint8")).save(path)
    return {"photo": name, "url": public_url.generated_url(path), "width": shots[0].width, "height": shots[0].height,
            "frames_averaged": kept, "frames_taken": len(shots),
            "blown_out": round(float((mean.max(axis=2) >= 250).mean()), 3)}
