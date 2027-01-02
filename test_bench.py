"""Tests for the bench in bench/: no network, no real detector. Run: run_tests.py test_bench.py"""
from __future__ import annotations

import contextlib
import hashlib
import http.server
import io
import json
import logging
import os
import re
import sys
import tempfile
import threading
import types
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "bench")]
import fetch  # noqa: E402
import photos  # noqa: E402
import report  # noqa: E402
import run  # noqa: E402
from camera import detector  # noqa: E402

ENV, TOKEN, H2D = "BAMBU_MCP_DETECTOR_URL", "BAMBU_MCP_DETECTOR_TOKEN_FILE", "Bambu Lab H2D"
HEADER = "file,truth,printer_model,taken_at,filament,plate,chamber_light,note\n"
API = f"/api/datasets/{fetch.SKZ}/revision/{fetch.SKZ_REV}"
RES = f"/datasets/{fetch.SKZ}/resolve/{fetch.SKZ_REV}/"


def _pic(fmt: str = "JPEG", size: tuple[int, int] = (64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, format=fmt)
    return buf.getvalue()


def _write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())


def _reply(handler, status: int, body: bytes, declared: int | None = None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body) if declared is None else declared))
    handler.end_headers()
    handler.wfile.write(body)


class _Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


def _serve(handler: type) -> str:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}"


def _hub(routes: dict) -> tuple[str, dict[str, int]]:
    """Routes map a path to a function of the request count returning (status, body[, declared length])."""
    counts: dict[str, int] = {}

    class Hub(_Quiet):
        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            counts[path] = counts.get(path, 0) + 1
            _reply(self, *routes.get(path, lambda n: (404, b""))(counts[path]))

    return _serve(Hub), counts


def _skz_routes(names: list[str], extra: dict | None = None) -> dict:
    routes = {API: lambda n: (200, json.dumps({"siblings": [{"rfilename": x} for x in names]}).encode())}
    routes.update({RES + x: (lambda n, x=x: (200, x.encode())) for x in names})
    return {**routes, **(extra or {})}


def _call(fn, *args) -> tuple[object, str, str]:
    """Run fn with stdout and stderr kept: returns (return value or exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = fn(*args)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def _logs(name: str):
    """The messages a bench logger writes while the block runs."""
    seen: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    grab = Grab()
    logging.getLogger("bambu_mcp." + name).addHandler(grab)
    try:
        yield seen
    finally:
        logging.getLogger("bambu_mcp." + name).removeHandler(grab)


@contextlib.contextmanager
def _pyarrow(tables: dict | None):
    """A stand-in pyarrow: tables maps a parquet file name to its rows. None makes the import fail."""
    if tables is None:
        with mock.patch.dict(sys.modules, {"pyarrow": None}):
            yield
        return
    pq = types.ModuleType("pyarrow.parquet")
    pq.read_table = lambda path: types.SimpleNamespace(to_pylist=lambda: tables[Path(path).name])
    pa = types.ModuleType("pyarrow")
    pa.parquet = pq
    with mock.patch.dict(sys.modules, {"pyarrow": pa, "pyarrow.parquet": pq}):
        yield


@contextlib.contextmanager
def _detector(url: str | None):
    with mock.patch.dict(os.environ):
        os.environ.pop(TOKEN, None)
        os.environ.pop(ENV, None)
        if url:
            os.environ[ENV] = url
        yield


def _stand_in() -> str:
    """A local detector: it fetches the picture it is sent the address of, then answers one failure box."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    class Handler(_Quiet):
        def do_GET(self) -> None:
            picture = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["img"][0]
            try:
                with opener.open(picture, timeout=5) as resp:
                    resp.read()
            except OSError:
                return _reply(self, 500, b"")
            _reply(self, 200, json.dumps({"detections": [["failure", 0.9, [0.5, 0.5, 0.2, 0.2]]]}).encode())

    return _serve(Handler)


def _own_folder(root: Path, rows=None) -> Path:
    """rows: (file, truth, printer, taken_at, note). The default lists gone.png but does not write it."""
    own = root / "own"
    rows = rows if rows is not None else [
        ("a.png", "failure", "Unknown printer", "2027-01-02T10:00:00", ""),
        ("b.jpg", "good", "Unknown printer", "2027-01-02T11:00:00", ""),
        ("gone.png", "good", "Unknown printer", "2027-01-02T12:00:00", "")]
    for f, *_ in rows:
        if f.endswith(".png") and f != "gone.png":
            _write(own / f, _pic("PNG"))
        elif f.endswith(".jpg"):
            _write(own / f, _pic("JPEG"))
    _write(own / "own.csv", HEADER + "".join(f"{f},{t},{p},{k},PLA,p1,on,{n}\n" for f, t, p, k, n in rows))
    return own


def _photo(name: str, data: bytes, own: dict | None = None) -> photos.Photo:
    return photos.Photo(f"own/{name}", "own", "p", "good", None, lambda: data, own)


def _app(path: str, query: str = "") -> tuple[str, bytes]:
    seen: dict[str, str] = {}
    body = b"".join(run._frame_app({"PATH_INFO": path, "QUERY_STRING": query},
                                   lambda status, headers: seen.update(status=status)))
    return seen["status"], body


def _p(rid: str, truth: str, score: float, **extra) -> dict:
    row = {"id": rid, "set": rid.split("/")[0], "print_id": rid, "truth": truth, "score": score, "tangle": 0.05,
           "place": [0.5, 0.5]}
    return {**row, **extra}


def _find(lines: list[str], text: str) -> str:
    hits = [line for line in lines if text in line]
    assert len(hits) == 1, (text, hits)
    return hits[0]


def _rows(skz_caught, skz_fail, skz_good_over, skz_good, jav_caught, jav_fail, errors=0) -> list[dict]:
    rows = [_p(f"skz/f{i}", "failure", 0.5 if i < skz_caught else 0.1) for i in range(skz_fail)]
    rows += [_p(f"skz/g{i}", "good", 0.5 if i < skz_good_over else 0.1) for i in range(skz_good)]
    rows += [_p(f"javiai/f{i}", "failure", 0.5 if i < jav_caught else 0.1) for i in range(jav_fail)]
    return rows + [{"id": f"own/e{i}", "set": "own", "error": "x"} for i in range(errors)]


# ---- fetch ----

def test_fetch_takes_the_four_prefixes_only_and_skips_what_is_there() -> None:
    names = ["images/test/a.png", "images/val/b.png", "images/train/c.png", "labels/test/a.txt",
             "labels/val/b.txt", "README.md"]
    base, counts = _hub(_skz_routes(names))
    with tempfile.TemporaryDirectory() as tmp:
        assert _call(fetch.fetch, Path(tmp), ["skz"], None, None, base, 0.01)[0] == 0
        got = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*") if p.is_file())
        assert _call(fetch.fetch, Path(tmp), ["skz"], None, None, base, 0.01)[0] == 0  # a second run fetches nothing
    assert got == ["images/test/a.png", "images/val/b.png", "labels/test/a.txt", "labels/val/b.txt"], got
    assert RES + "images/train/c.png" not in counts and RES + "README.md" not in counts
    assert counts[RES + "images/test/a.png"] == 1


def test_fetch_retries_then_names_the_file_that_never_comes() -> None:
    base, counts = _hub(_skz_routes(["images/test/flaky.png", "images/test/dead.png"], {
        RES + "images/test/flaky.png": lambda n: (500, b"") if n <= 3 else (200, b"fl"),
        RES + "images/test/dead.png": lambda n: (500, b"")}))
    with tempfile.TemporaryDirectory() as tmp:
        code, _, err = _call(fetch.fetch, Path(tmp), ["skz"], None, None, base, 0.01)
        assert (Path(tmp) / "images/test/flaky.png").read_bytes() == b"fl"
    assert code == 1 and "FAILED images/test/dead.png: no answer after 4 tries" in err, err
    assert counts[RES + "images/test/flaky.png"] == 4 and counts[RES + "images/test/dead.png"] == 4
    assert "Traceback" not in err


def test_fetch_cut_off_write_leaves_no_file_and_bad_listings_are_named() -> None:
    base, _ = _hub(_skz_routes(["images/test/cut.png"],
                               {RES + "images/test/cut.png": lambda n: (200, b"12345", 500)}))  # 500 declared, 5 sent
    with tempfile.TemporaryDirectory() as tmp:
        code, _, err = _call(fetch.fetch, Path(tmp), ["skz"], None, None, base, 0.01)
        assert code == 1 and "FAILED images/test/cut.png" in err and "Traceback" not in err, err
        assert not (Path(tmp) / "images/test/cut.png").exists() and list(Path(tmp).rglob("*.part")) == []
    for route, expect in [(lambda n: (500, b""), "FAILED skz listing: no answer after 4 tries"),
                          (lambda n: (200, b"<html>"), "FAILED skz listing: the answer is not JSON")]:
        base, _ = _hub({API: route})
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = _call(fetch.fetch, Path(tmp), ["skz"], None, None, base, 0.01)
        assert code == 1 and expect in err and "Traceback" not in err, err


def test_fetch_javiai_file_revision_and_two_parquet_refused() -> None:
    api = f"/api/datasets/{fetch.JAVIAI}"
    one = {"sha": "abc123", "siblings": [{"rfilename": "data/t.parquet"}, {"rfilename": "README.md"}]}
    base, _ = _hub({api: lambda n: (200, json.dumps(one).encode()),
                    f"/datasets/{fetch.JAVIAI}/resolve/abc123/data/t.parquet": lambda n: (200, b"PQ")})
    with tempfile.TemporaryDirectory() as tmp:
        assert _call(fetch.fetch, Path(tmp), ["javiai"], None, None, base, 0.01)[0] == 0
        assert (Path(tmp) / "javiai/data/t.parquet").read_bytes() == b"PQ"
        assert (Path(tmp) / "javiai/REVISION").read_text() == "abc123\n"
    two = {"sha": "abc123", "siblings": [{"rfilename": "a.parquet"}, {"rfilename": "b.parquet"}]}
    base, _ = _hub({api: lambda n: (200, json.dumps(two).encode())})
    with tempfile.TemporaryDirectory() as tmp:
        code, _, err = _call(fetch.fetch, Path(tmp), ["javiai"], None, None, base, 0.01)
    assert code == 1 and "FAILED javiai: expected one parquet file, found 2" in err, err


def test_fetch_refusals_checksum_and_the_path_that_leaves_the_folder() -> None:
    url = "https://example.test/model.onnx"
    for argv in (["d", "--model", url], ["d", "--model-sha256", "0" * 64], ["d", "--model", url, "--model-sha256", "xy"],
                 ["d", "--model", url, "--model-sha256", "G" * 64], [str(fetch.REPO_ROOT / "bench" / "zz")]):
        assert _call(fetch.main, argv)[0] == 2, argv
    base, _ = _hub({"/model.onnx": lambda n: (200, b"model-bytes")})
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        assert _call(fetch.fetch, root / "m1", [], base + "/model.onnx", "0" * 64, base, 0.01)[0] == 1
        assert not (root / "m1/model/model.onnx").exists()  # a wrong checksum keeps nothing
        good = hashlib.sha256(b"model-bytes").hexdigest()
        assert _call(fetch.fetch, root / "m2", [], base + "/model.onnx", good, base, 0.01)[0] == 0
        assert (root / "m2/model/model.onnx").read_bytes() == b"model-bytes"
        assert fetch._download(base + "/x", root / "m2" / ".." / "escape.bin", root / "m2", 0.01) \
            == "the path leaves the folder"
        assert not (root / "escape.bin").exists()


def test_fetch_refuses_model_without_checksum_before_any_download() -> None:
    with mock.patch.object(fetch, "fetch") as fetched, tempfile.TemporaryDirectory() as tmp:
        code, _, err = _call(fetch.main, [tmp, "--model", "https://example.test/m.onnx"])
    assert code == 2 and "come together" in err and not fetched.called, (code, err)


def test_fetch_refuses_checksum_without_model_before_any_download() -> None:
    with mock.patch.object(fetch, "fetch") as fetched, tempfile.TemporaryDirectory() as tmp:
        code, _, err = _call(fetch.main, [tmp, "--model-sha256", "0" * 64])
    assert code == 2 and "come together" in err and not fetched.called, (code, err)


def test_fetch_refuses_a_checksum_that_is_not_64_hex_before_any_download() -> None:
    for sha in ("0" * 63, "0" * 65, "g" * 64):
        with mock.patch.object(fetch, "fetch") as fetched, tempfile.TemporaryDirectory() as tmp:
            code, _, err = _call(fetch.main, [tmp, "--model", "https://example.test/m.onnx", "--model-sha256", sha])
        assert code == 2 and "64 hex" in err and not fetched.called, (sha, code, err)


class _Killed(BaseException):
    """A stand-in for a process killed in the middle of a write: nothing in the code catches it."""


def test_a_half_file_never_stands_under_its_final_name() -> None:
    base, _ = _hub({"/model.onnx": lambda n: (200, b"model-bytes-here")})
    real_write = Path.write_bytes

    def half_then(failure: BaseException):
        def write(self, data: bytes) -> int:
            real_write(self, data[: len(data) // 2])  # half the bytes reach the file, then the write fails
            raise failure
        return write

    for failure in (OSError("disk full"), _Killed()):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "write_bytes", half_then(failure)):
            try:
                code, _, err = _call(fetch.fetch, Path(tmp), [], base + "/model.onnx", None, base, 0.01)
            except _Killed:
                code, err = "killed", ""
            assert not (Path(tmp) / "model" / "model.onnx").exists(), type(failure).__name__
            if isinstance(failure, OSError):
                assert not list(Path(tmp).rglob("*.part")), "a part file is left behind"
        if isinstance(failure, OSError):
            assert code == 1 and "the write failed" in err, (code, err)


def test_fetch_both_sets_by_default() -> None:
    seen: list[list[str]] = []
    with mock.patch.object(fetch, "fetch", lambda out, sets, *a, **k: seen.append(sets) or 0):
        with tempfile.TemporaryDirectory() as tmp:
            assert fetch.main([tmp]) == 0
    assert seen == [["skz", "javiai"]], seen


# ---- photos ----

def test_photos_javiai_ids_are_row_numbers_over_the_files() -> None:
    tables = {"a.parquet": [{"image_id": 52, "objects": {"categories": [3]}, "image": {"bytes": b"p0"}},
                            {"image_id": 52, "objects": {"categories": [0]}, "image": {"bytes": b"p1"}}],
              "b.parquet": [{"image_id": 52, "objects": {"categories": [1]}, "image": {"bytes": b"p2"}}]}
    with tempfile.TemporaryDirectory() as tmp, _pyarrow(tables):
        for name in tables:
            _write(Path(tmp) / "javiai" / name, b"x")
        got = list(photos.photos(Path(tmp)))
    assert [p.id for p in got] == ["javiai/0", "javiai/1", "javiai/2"]
    assert [p.truth for p in got] == ["failure", "other", "good"] and got[2].load() == b"p2"


def test_photos_pyarrow_missing_and_duplicate_id_stop_with_plain_message() -> None:
    with tempfile.TemporaryDirectory() as tmp, _pyarrow(None):
        _write(Path(tmp) / "javiai/t.parquet", b"x")
        try:
            list(photos.photos(Path(tmp)))
            raise AssertionError("no error when pyarrow is missing")
        except photos.PhotoError as exc:
            assert "pyarrow is missing" in str(exc)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for split in ("test", "val"):
            _write(root / f"images/{split}/a.png", _pic("PNG"))
            _write(root / f"labels/{split}/a.txt", "0 0.5 0.5 0.1 0.1\n")
        try:
            list(photos.photos(root))
            raise AssertionError("two photos with one id were scored")
        except photos.PhotoError as exc:
            assert "two photos share the id skz/a" in str(exc)


def test_photo_truth_and_print_by_label_kind_and_stem() -> None:
    labels = {"a__1": "2 0.5 0.5 0.1 0.1\n", "b__2": "4 0.5 0.5 0.1 0.1\n",
              "c__3": "3 0.5 0.5 0.1 0.1\n4 0.5 0.5 0.1 0.1\n", "plain": "0 0.5 0.5 0.1 0.1\n"}
    with tempfile.TemporaryDirectory() as tmp:
        for stem, label in labels.items():
            _write(Path(tmp) / f"images/test/{stem}.png", _pic("PNG"))
            _write(Path(tmp) / f"labels/test/{stem}.txt", label)
        got = {p.id: p for p in photos.photos(Path(tmp))}
    assert got["skz/a__1"].truth == "good" and got["skz/a__1"].print_id == "a"  # class 2 is not other
    assert got["skz/b__2"].truth == "other" and got["skz/b__2"].print_id == "b"  # class 4 is other
    assert got["skz/c__3"].truth == "failure" and got["skz/c__3"].print_id == "c"  # a failure wins over other
    assert got["skz/plain"].truth == "good" and got["skz/plain"].print_id == "plain"


def test_own_dropped_notes_each_alone_and_other_notes_stay() -> None:
    for note in ("drawn", "light test"):
        rows = [("d.png", "good", H2D, "2027-01-02T10:00:00", note), ("k.png", "good", H2D, "2027-01-02T12:00:00", "keep")]
        with tempfile.TemporaryDirectory() as tmp:
            got = list(photos.photos(Path(tmp) / "none", _own_folder(Path(tmp), rows)))
        assert [p.id for p in got] == ["own/k.png"], (note, [p.id for p in got])
        assert got[0].print_id == f"{H2D}/p1"  # one print is its printer and plate


def test_each_photo_is_sent_with_its_own_bytes() -> None:
    rows = [{"image_id": i, "objects": {"categories": [1]}, "image": {"bytes": b"p%d" % i}} for i in range(3)]
    with tempfile.TemporaryDirectory() as tmp, _pyarrow({"a.parquet": rows}):
        _write(Path(tmp) / "javiai/a.parquet", b"x")
        got = list(photos.photos(Path(tmp)))
        sent = [p.load() for p in got]  # read only after the whole list is built
    assert sent == [b"p0", b"p1", b"p2"], sent


def test_photos_biggest_tangle_of_several() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write(root / "images/test/t.png", _pic("PNG"))
        _write(root / "labels/test/t.txt", "0 0.5 0.5 0.9 0.9\n3 0.1 0.2 0.2 0.1\n3 0.3 0.7 0.1 0.5\n")
        _write(root / "images/test/u.png", _pic("PNG"))
        _write(root / "labels/test/u.txt", "0 0.5 0.5 0.9 0.9\n")
        got, good = photos.photos(root)
    assert abs(got.tangle - 0.05) < 1e-9 and got.place == (0.3, 0.7), got
    assert good.tangle is None and good.place is None, good


def test_own_out_of_time_order_left_out_count_and_bad_rows_refused() -> None:
    rows = [("z.png", "good", H2D, "2027-01-02T10:10:00", ""), ("a.png", "good", H2D, "2027-01-02T10:00:00", ""),
            ("b.png", "good", H2D, "2027-01-02T10:01:00", ""),  # exactly 60 s after a: same moment
            ("g.png", "failure", H2D, "2027-01-02T10:01:01", ""),  # 61 s after a: counted
            ("d.png", "good", H2D, "2027-01-02T10:01:30", ""),  # 29 s after g: same moment
            ("f.png", "good", "Other Printer", "2027-01-02T10:01:30", "")]
    with tempfile.TemporaryDirectory() as tmp:
        with _logs("photos") as seen:
            ids = [p.id for p in photos.photos(Path(tmp) / "none", _own_folder(Path(tmp), rows))]
    assert ids == ["own/z.png", "own/a.png", "own/g.png", "own/f.png"], ids
    assert any("2 left out" in m for m in seen), seen
    twice = [("a.png", "good", H2D, "2027-01-02T10:00:00", ""), ("a.png", "good", H2D, "2027-01-02T12:00:00", "")]
    with tempfile.TemporaryDirectory() as tmp:
        with _logs("photos") as seen:
            ids = [p.id for p in photos.photos(Path(tmp) / "none", _own_folder(Path(tmp), twice))]
    assert ids == ["own/a.png"] and any("1 listed twice" in m for m in seen), (ids, seen)
    for row, expect in [(("a.png", "maybe", H2D, "2027-01-02T10:00:00", ""), "unknown truth 'maybe'"),
                        (("../x.png", "good", H2D, "2027-01-02T10:00:00", ""), "leaves the own folder")]:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                list(photos.photos(Path(tmp) / "none", _own_folder(Path(tmp), [row])))
                raise AssertionError(f"accepted {row[0]}")
            except photos.PhotoError as exc:
                assert expect in str(exc), exc


# ---- run ----

def test_frame_route_404_on_other_paths_and_the_key_once() -> None:
    key = detector.hold(b"frame")
    assert _app("/other", f"key={key}")[0] == "404 Not Found"
    assert _app(run.FRAME_ROUTE, f"key={key}") == ("200 OK", b"frame")
    assert _app(run.FRAME_ROUTE, f"key={key}")[0] == "404 Not Found"


def test_png_is_sent_as_jpeg_q95_and_a_jpeg_as_it_is() -> None:
    sent: list[bytes] = []
    png, jpg = _pic("PNG"), _pic("JPEG")
    with mock.patch.object(detector, "detect", lambda jpeg, base: sent.append(jpeg) or []):
        run._measure(_photo("p.png", png), "http://x", False)
        run._measure(_photo("j.jpg", jpg), "http://x", False)
    buf = io.BytesIO()
    Image.open(io.BytesIO(png)).convert("RGB").save(buf, format="JPEG", quality=95)
    assert sent == [buf.getvalue(), jpg]


def test_own_frames_use_their_printer_model_bed_and_views_only_if_asked() -> None:
    frame = _pic("JPEG", (1680, 1080))  # the H2D picture size; the corner (0, 0) is off its bed
    box = [detector.Box(0.9, 0.0, 0.0, 10.0, 10.0)]
    meta = {"printer_model": H2D, "filament": "PLA", "plate": "p1", "chamber_light": "on"}
    with mock.patch.object(detector, "detect", lambda jpeg, base: box):
        on_h2d = run._measure(_photo("a.jpg", frame, meta), "http://x", False)
        unknown = run._measure(_photo("b.jpg", frame, dict(meta, printer_model="Unknown printer")), "http://x", False)
        viewed = run._measure(_photo("b.jpg", frame, None), "http://x", True)
    assert on_h2d["score"] == 0.0 and abs(unknown["score"] - 0.9) < 1e-9, (on_h2d, unknown)
    assert "views" not in on_h2d and len(viewed["views"]) == 4
    assert on_h2d["place"] is None


def test_the_run_file_keeps_where_the_tangle_is() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _write(Path(tmp) / "images/test/t.png", _pic("PNG"))
        _write(Path(tmp) / "labels/test/t.txt", "3 0.3 0.7 0.1 0.5\n")
        (photo,) = photos.photos(Path(tmp))
    with mock.patch.object(detector, "detect", lambda jpeg, base: []):
        line = json.loads(json.dumps(run._measure(photo, "http://x", False)))
    assert line["place"] == [0.3, 0.7] and abs(line["tangle"] - 0.05) < 1e-9, line


def test_run_limit_counts_new_photos_errors_run_again_and_last_line_numbers() -> None:
    url = _stand_in()
    with tempfile.TemporaryDirectory() as tmp:
        own = _own_folder(Path(tmp))
        out, nowhere = Path(tmp) / "out.jsonl", str(Path(tmp) / "none")
        with _detector(url):
            one = _call(run.main, [nowhere, str(out), "--own", str(own), "--limit", "1"])
            two = _call(run.main, [nowhere, str(out), "--own", str(own), "--limit", "1"])
            rest = _call(run.main, [nowhere, str(out), "--own", str(own)])
        assert one[0] == 0 and re.search(r"^photos 1, errors 0, median \d+\.\d{2} s, worst \d+\.\d{2} s$",
                                         one[1], re.M), one
        assert two[0] == 0 and "photos 1, errors 0" in two[1], two  # the limit counts only new photos
        assert "photos 1, errors 1" in rest[1], rest  # gone.png is the one error
        _write(own / "gone.png", _pic("PNG"))
        with _detector(url):
            fixed = _call(run.main, [nowhere, str(out), "--own", str(own)])
        assert "photos 1, errors 0" in fixed[1], fixed  # an error line is run again
        assert all("error" not in r for r in report.load([out]))


def test_run_damaged_last_line_does_not_stop_or_join_the_next() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        own = _own_folder(Path(tmp), [("a.png", "failure", "Unknown printer", "2027-01-02T10:00:00", "")])
        out = Path(tmp) / "out.jsonl"
        out.write_bytes(b'{"id": "own/a.png", "set": "own"')  # cut off by a kill, no newline
        with _detector(_stand_in()):
            code, _, err = _call(run.main, [str(Path(tmp) / "none"), str(out), "--own", str(own)])
        rows = [json.loads(line) for line in out.read_text().splitlines()]
        assert code == 0 and out.read_bytes().endswith(b"\n") and [r["id"] for r in rows] == ["own/a.png"], err
        assert "error" not in rows[0]


def test_run_exit_2_without_detector_and_with_pyarrow_missing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        with _detector(None):
            code, _, err = _call(run.main, [str(Path(tmp) / "none"), str(Path(tmp) / "o.jsonl")])
        assert code == 2 and "BAMBU_MCP_DETECTOR_URL" in err, err
        _write(Path(tmp) / "javiai/t.parquet", b"x")
        with _detector(_stand_in()), _pyarrow(None):
            code, _, err = _call(run.main, [tmp, str(Path(tmp) / "o.jsonl")])
    assert code == 2 and "pyarrow is missing" in err, (code, err)


def test_run_binds_loopback_only_for_a_loopback_host() -> None:
    class Fake:
        server_address = ("127.0.0.1", 1)

        def serve_forever(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

        def server_close(self) -> None:
            pass

    for host, bind in {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "host.example.test": "0.0.0.0",
                       "192.0.2.7": "0.0.0.0"}.items():
        seen: list[str] = []
        with tempfile.TemporaryDirectory() as tmp, _detector("http://127.0.0.1:9"), \
                mock.patch.object(run, "bind_api_server", lambda h, p, app: seen.append(h) or Fake()):
            code, _, err = _call(run.main, [str(Path(tmp) / "none"), str(Path(tmp) / "o.jsonl"), "--host", host])
        assert code == 0 and seen == [bind], (host, seen, err)


def test_run_crop_views_corners() -> None:
    assert run.crop_box(100, 50, 0.0, 0.0) == (0, 0, 60, 30) and run.crop_box(100, 50, 0.4, 0.0) == (40, 0, 100, 30)
    assert run.crop_box(100, 50, 0.0, 0.4) == (0, 20, 60, 50) and run.crop_box(100, 50, 0.4, 0.4) == (40, 20, 100, 50)


# ---- report ----

def test_pass_line_edges_each_part_both_sides() -> None:
    cases = [(_rows(165, 300, 0, 0, 0, 0), "SKZ catch", True), (_rows(164, 300, 0, 0, 0, 0), "SKZ catch", False),
             (_rows(300, 299, 0, 0, 0, 0), "SKZ catch", False), (_rows(0, 0, 2, 270, 0, 0), "SKZ false", True),
             (_rows(0, 0, 3, 270, 0, 0), "SKZ false", False), (_rows(0, 0, 2, 269, 0, 0), "SKZ false", False),
             (_rows(0, 0, 0, 0, 23, 45), "Javiai catch", True), (_rows(0, 0, 0, 0, 22, 45), "Javiai catch", False),
             (_rows(0, 0, 0, 0, 23, 44), "Javiai catch", False), (_rows(0, 0, 0, 0, 0, 0, errors=1), "no errors", False)]
    for rows, start, met in cases:
        assert [m for text, m in report.checks(rows) if text.startswith(start)] == [met], (start, met)
    assert all(met for _, met in report.checks(_rows(165, 300, 2, 270, 23, 45)))


def test_pass_line_every_number_both_sides() -> None:
    cases = [(_rows(150, 300, 0, 0, 0, 0), "SKZ catch", False), (_rows(164, 300, 0, 0, 0, 0), "SKZ catch", False),
             (_rows(165, 300, 0, 0, 0, 0), "SKZ catch", True), (_rows(165, 299, 0, 0, 0, 0), "SKZ catch", False),
             (_rows(0, 0, 2, 270, 0, 0), "SKZ false", True), (_rows(0, 0, 3, 270, 0, 0), "SKZ false", False),
             (_rows(0, 0, 2, 269, 0, 0), "SKZ false", False), (_rows(0, 0, 0, 270, 0, 0), "SKZ false", True),
             (_rows(0, 0, 0, 0, 50, 100), "Javiai catch", False), (_rows(0, 0, 0, 0, 51, 100), "Javiai catch", True),
             (_rows(0, 0, 0, 0, 22, 45), "Javiai catch", False), (_rows(0, 0, 0, 0, 23, 45), "Javiai catch", True),
             (_rows(0, 0, 0, 0, 23, 44), "Javiai catch", False), (_rows(0, 0, 0, 0, 0, 0), "no errors", True),
             (_rows(0, 0, 0, 0, 0, 0, errors=1), "no errors", False)]
    for rows, start, met in cases:
        assert [m for text, m in report.checks(rows) if text.startswith(start)] == [met], (start, met)


def test_scores_at_the_limits_and_tangle_sizes_at_their_edges() -> None:
    rows = [_p("skz/f1", "failure", 0.38), _p("skz/f2", "failure", 0.78), _p("skz/g1", "good", 0.38)]
    line = _find(report.render(rows, None), "one lab camera: at 0.38")
    assert "at 0.38 catch 2 of 2" in line and "at 0.78 catch 1 of 2" in line and "false 1 of 1" in line, line
    edges = [_p("skz/t1", "failure", 0.5, tangle=0.0199), _p("skz/t2", "failure", 0.5, tangle=0.02),
             _p("skz/t3", "failure", 0.5, tangle=0.08)]
    lines = report.render(edges, None)
    for size in ("under 2%", "2 to 8%", "over 8%"):
        assert _find(lines, f"tangle {size}: catch at 0.38 1 of 1").endswith("(100.0%)")


def test_the_thirds_of_the_picture_at_their_edges_and_a_failure_with_no_place() -> None:
    third = 1 / 3
    rows = [_p("skz/a", "failure", 0.5, place=[0.0, 2 * third]), _p("skz/b", "failure", 0.1, place=[0.33, 1.0]),
            _p("skz/c", "failure", 0.5, place=[third, 0.66]), _p("skz/d", "failure", 0.5, place=[2 * third, 0.33]),
            _p("skz/e", "failure", 0.5, place=[1.0, third]), _p("skz/g", "good", 0.5, place=None)]
    want = {"left": "1 of 2", "middle across": "1 of 1", "right": "2 of 2",
            "upper": "1 of 1", "middle down": "2 of 2", "lower": "1 of 2"}
    lines = report.render(rows, None)
    for name, got in want.items():
        assert f"catch at 0.38 {got} (" in _find(lines, f"tangle in the {name} third"), (name, lines)
    assert not [line for line in lines if "no place" in line]
    old = _p("skz/o", "failure", 0.5)
    del old["place"]  # a run file from before the place was kept
    lines = report.render([*rows, old, _p("skz/n", "failure", 0.5, place=None)], None)
    assert _find(lines, "no place in the run file").endswith(": 2") and "1 of 2" in _find(lines, "the lower third")


def test_old_score_is_the_sum_of_its_boxes_and_only_failures_compare() -> None:
    old = [{"id": "a", "set": "skz", "det": [[0.2, 0, 0, 1, 1], [0.15, 0, 0, 1, 1]]},
           {"id": "g", "set": "skz", "det": [[0.1, 0, 0, 1, 1]]},
           {"id": "k", "set": "skz", "det": [[0.5, 0, 0, 1, 1]]}]  # caught before and now: not a change
    rows = [_p("skz/a", "failure", 0.5), _p("skz/g", "good", 0.5), _p("skz/h", "failure", 0.5),
            _p("skz/k", "failure", 0.6)]
    assert [(rid, round(b, 6), n) for rid, b, n in report.changed_sides(rows, old)] == [("skz/a", 0.35, 0.5)]


def test_a_print_counts_when_one_of_its_photos_is_caught_and_middle_scores() -> None:
    rows = [_p("skz/p1a", "failure", 0.1, print_id="p1"), _p("skz/p1b", "failure", 0.5, print_id="p1"),
            _p("skz/p2a", "failure", 0.1, print_id="p2"), _p("skz/m1", "failure", 0.2),
            _p("skz/m2", "failure", 0.6), _p("skz/g1", "good", 0.1)]
    lines = report.render(rows, None)
    assert _find(lines, "prints caught in at least one photo at 0.38").endswith("2 of 4 (50.0%)"), lines
    assert _find(lines, "median score of failure: 0.200 of 5") and _find(lines, "median score of good: 0.100 of 1")


def test_a_print_is_falsely_called_when_one_of_its_good_photos_is_and_its_failures_do_not_count() -> None:
    rows = [_p("skz/p1a", "good", 0.1, print_id="p1"), _p("skz/p1b", "good", 0.38, print_id="p1"),
            _p("skz/p2a", "good", 0.37, print_id="p2"), _p("skz/p2b", "failure", 0.9, print_id="p2"),
            _p("skz/p3a", "good", 0.78, print_id="p3"), _p("javiai/p4", "good", 0.9, print_id="p4"),
            _p("skz/p5", "failure", 0.1, print_id="p5")]
    lines = report.render(rows, None)
    want = "skz good photos, 3 prints, one lab camera, prints falsely called in at least one photo at "
    assert _find(lines, want + "0.38").endswith(": 2 of 3 (66.7%)"), lines
    assert _find(lines, want + "0.78").endswith(": 1 of 3 (33.3%)"), lines
    assert _find(lines, "prints caught in at least one photo at 0.38").endswith(": 1 of 2 (50.0%)"), lines


def test_the_middle_band_holds_its_low_edge_and_not_its_high_one() -> None:
    rows = [_p(f"skz/f{i}", "failure", s) for i, s in enumerate((0.379, 0.38, 0.779, 0.78))]
    rows += [_p("skz/g1", "good", 0.5), _p("skz/g2", "good", 0.9), _p("own/o", "good", 0.4, own=dict.fromkeys(
        ("printer_model", "filament", "plate", "chamber_light"), "x"))]
    lines = report.render(rows, None)
    assert _find(lines, "one lab camera, score from 0.38 to under 0.78").endswith(
        ": failure 2 of 4 (50.0%), good 1 of 2 (50.0%)"), lines
    assert _find(lines, "own, score from 0.38 to under 0.78").endswith(": failure 0 of 0 (0.0%), good 1 of 1 (100.0%)")


def test_our_frames_by_each_of_the_four_fields_and_the_four_views() -> None:
    own1 = {"printer_model": H2D, "filament": "PLA", "plate": "p1", "chamber_light": "on"}
    own2 = {"printer_model": "Other", "filament": "PETG", "plate": "p2", "chamber_light": "off"}
    lines = report.render([_p("own/a.png", "failure", 0.1, own=own1, views=[0.5, 0.1, 0.1, 0.1]),
                           _p("own/b.png", "failure", 0.5, own=own2, views=[0.1, 0.1, 0.1, 0.1]),
                           _p("own/c.png", "good", 0.1, own=own2)], None)
    for text in (f"own printer_model {H2D}:", "own filament PETG:", "own plate p2:", "own chamber_light off:"):
        _find(lines, text)
    assert _find(lines, "own failure at 0.38, catch:").endswith(
        "full frame 1 of 2 (50.0%), views alone 1 of 2 (50.0%), either 2 of 2 (100.0%)")


def test_labels_count_the_prints_of_the_photos_each_line_is_about() -> None:
    rows = [_p(f"skz/p{i}", "failure" if i < 41 else "good", 0.5, print_id=f"p{i}") for i in range(77)]
    lines = report.render(rows, None)
    _find(lines, "skz, 77 prints, one lab camera: at 0.38")
    _find(lines, "skz failures, 41 prints, one lab camera, failures with tangle under 2%")


def test_last_line_of_an_id_wins() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.jsonl"
        out.write_text(json.dumps({"id": "own/a.png", "set": "own", "error": "x"}) + "\n"
                       + json.dumps(_p("own/a.png", "good", 0.2)) + "\n")
        rows = report.load([out])
    assert len(rows) == 1 and "error" not in rows[0] and rows[0]["score"] == 0.2


def test_compare_many_files_exit_1_json_and_the_15_limit() -> None:
    for n in (15, 16):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out.jsonl"
            out.write_text("".join(json.dumps(_p(f"skz/f{i}", "failure", 0.5, print_id=f"p{i}")) + "\n"
                                   for i in range(n)))
            half = n // 2
            for name, ids in (("obico.0.jsonl", range(half)), ("obico.1.jsonl", range(half, n))):
                (root / name).write_text("".join(
                    json.dumps({"id": f"f{i}", "set": "skz", "det": [[0.1, 0, 0, 1, 1]]}) + "\n" for i in ids))
            js = root / "checks.json"
            code, text, _ = _call(report.main, [str(out), "--compare", str(root / "obico.0.jsonl"),
                                                str(root / "obico.1.jsonl"), "--json", str(js)])
            doc = json.loads(js.read_text())
        compare = [c for c in doc["checks"] if c["text"].startswith("compare")][0]
        assert compare["met"] is (n <= 15) and f"compare: {n} SKZ failures changed side" in text, (n, compare)
        assert code == 1 and "NOT MET" in text


def test_comparison_names_every_changed_photo() -> None:
    rows = [_p(f"skz/c{i}", "failure", 0.5) for i in range(3)]
    old = [{"id": f"c{i}", "set": "skz", "det": [[0.1, 0, 0, 1, 1]]} for i in range(3)]
    lines = report.render(rows, report.changed_sides(rows, old))
    for i in range(3):
        _find(lines, f"skz/c{i}: first bench 0.100, now 0.500")


def test_pass_line_is_the_line_in_the_readme() -> None:
    readme = (HERE / "bench" / "README.md").read_text(encoding="utf-8")
    texts = [t for t, _ in report.checks([_p("skz/f1", "failure", 0.5)], changed=[])]
    phrases = [re.search(r"need (.+)$", t).group(1) for t in texts if ", need " in t]
    assert len(phrases) == 4, texts
    for phrase in phrases + ["no errors"]:
        assert phrase in readme, phrase


def test_report_exit_1_with_not_met_in_the_text() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.jsonl"
        out.write_text(json.dumps(_p("skz/f1", "failure", 0.5)) + "\n")
        code, text, _ = _call(report.main, [str(out)])
    assert code == 1 and "SKZ catch at 0.38" in text and "NOT MET" in text


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
