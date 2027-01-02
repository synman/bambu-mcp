"""Score each bench photo through the server's own detector path: one JSON line per photo.

Usage: run.py DIR OUT.jsonl [--own FOLDER] [--views] [--limit N] [--port P] [--host NAME]
The detector's address and token come only from BAMBU_MCP_DETECTOR_URL and BAMBU_MCP_DETECTOR_TOKEN_FILE.
"""
from __future__ import annotations

import argparse
import io
import ipaddress
import json
import logging
import statistics
import sys
import threading
import time
from itertools import islice
from pathlib import Path
from urllib.parse import parse_qs

from PIL import Image

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from api_server import bind_api_server  # noqa: E402
from camera import detector, failure_view  # noqa: E402
from photos import photos  # noqa: E402

log = logging.getLogger("bambu_mcp." + __name__)
FRAME_ROUTE = "/api/detector_frame"
VIEWS = ((0.0, 0.0), (0.4, 0.0), (0.0, 0.4), (0.4, 0.4))  # each view is 60% wide and tall


def _frame_app(environ, start_response):
    """The one-use picture route: the detector fetches its frame here once, by key. Any other path is a 404."""
    key = parse_qs(environ.get("QUERY_STRING", "")).get("key", [""])[0]
    jpeg = detector.take(key) if environ.get("PATH_INFO") == FRAME_ROUTE else None
    if jpeg is None:
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"no such frame"]
    start_response("200 OK", [("Content-Type", "image/jpeg"), ("Cache-Control", "no-store")])
    return [jpeg]


def _encode(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def crop_box(width: int, height: int, x: float, y: float) -> tuple[int, int, int, int]:
    left, top = round(x * width), round(y * height)
    return left, top, left + round(0.6 * width), top + round(0.6 * height)


def _marked(jpeg: bytes, size: tuple[int, int], model: str | None, frame_base: str):
    return failure_view.marked(detector.detect(jpeg, frame_base), model, size)


def _measure(photo, frame_base: str, views: bool) -> dict:
    line = {"id": photo.id, "set": photo.set, "print_id": photo.print_id, "truth": photo.truth,
            "tangle": photo.tangle, "place": photo.place, "own": photo.own}
    start = time.perf_counter()
    try:
        data = photo.load()
        raw = Image.open(io.BytesIO(data))
        img = raw.convert("RGB")
        if raw.format != "JPEG":  # the server sends JPEG, so a PNG becomes JPEG first
            data = _encode(img)
        model = photo.own["printer_model"] if photo.own else None
        score, boxes = _marked(data, img.size, model, frame_base)
        line |= {"width": img.width, "height": img.height, "score": score, "boxes": boxes}
        if views:
            crops = (img.crop(crop_box(img.width, img.height, x, y)) for x, y in VIEWS)
            line["views"] = [_marked(_encode(c), c.size, model, frame_base)[0] for c in crops]
    except Exception as exc:  # one bad photo never stops the run; its error becomes its line
        log.warning("bench: %s failed: %s", photo.id, type(exc).__name__)
        line["error"] = f"{type(exc).__name__}: {exc}"
    line["seconds"] = round(time.perf_counter() - start, 3)
    return line


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _last_lines(out: Path) -> dict[str, dict]:
    """The last line of each id. A last line cut off by a kill is cut off the file, so it cannot join a new line."""
    if not out.exists():
        return {}
    data = out.read_bytes()
    if data and not data.endswith(b"\n"):
        data = data[: data.rfind(b"\n") + 1]
        out.write_bytes(data)
    last: dict[str, dict] = {}
    for line in data.decode("utf-8").splitlines():
        row = json.loads(line)
        last[row["id"]] = row
    return last


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score bench photos through the detector path.")
    ap.add_argument("dir", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--own", type=Path, help="folder of our own frames, with own.csv")
    ap.add_argument("--views", action="store_true", help="also score the four closer views")
    ap.add_argument("--limit", type=int, help="at most this many new photos")
    ap.add_argument("--port", type=int, default=0, help="port for the picture route; 0 picks one")
    ap.add_argument("--host", default="127.0.0.1", help="the name the detector uses to reach this node")
    args = ap.parse_args(argv)
    if not detector.configured():
        print("set BAMBU_MCP_DETECTOR_URL to the detector's address first", file=sys.stderr)
        return 2
    server = bind_api_server("127.0.0.1" if _loopback(args.host) else "0.0.0.0", args.port, _frame_app)
    threading.Thread(target=server.serve_forever, daemon=True, name="bench-frames").start()
    frame_base = f"http://{args.host}:{server.server_address[1]}"
    times: list[float] = []
    errors = 0
    try:
        done = {k for k, r in _last_lines(args.out).items() if "error" not in r}  # an error is run again
        todo = (p for p in photos(args.dir, args.own) if p.id not in done)
        if args.limit is not None:
            todo = islice(todo, args.limit)
        with args.out.open("a", encoding="utf-8") as out:
            for photo in todo:
                line = _measure(photo, frame_base, args.views)
                out.write(json.dumps(line) + "\n")
                out.flush()
                errors += "error" in line
                if "error" not in line:
                    times.append(line["seconds"])
    except RuntimeError as exc:  # pyarrow missing, or a set that cannot be scored
        print(exc, file=sys.stderr)
        return 2
    finally:
        server.shutdown()
        server.server_close()
    median = statistics.median(times) if times else 0
    print(f"photos {len(times) + errors}, errors {errors}, median {median:.2f} s, "
          f"worst {max(times, default=0):.2f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
