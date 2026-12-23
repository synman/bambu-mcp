"""The two-photo read: photo/texture.py, its tool, page and sheet, and the numbers its skill page states.

Tiles are drawn with known crests or grooves, so the right call is known. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_flow_texture.py
"""

import functools
import re
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import public_url  # noqa: E402
from photo import standard as std, texture as X  # noqa: E402
from test_flow_photos import _dirs  # noqa: E402
from tools import calibration_photos as tool  # noqa: E402

PX, GAP, MARGIN = 20, 60, 160  # pixels per mm, between tiles, round the group
DOC = " ".join((Path(__file__).parent / "skills/flow-tile-judge/references/two-photo-read.md").read_text().split())
KINDS = {"-9": -60, "-5": 0, "-3": 0, "0": 60}  # grey levels added on a narrow band of every line


@functools.cache
def shot(seed, turned=False):
    """(image, {label: corners}) of the KINDS, the second photo turned half a turn as a group."""
    wide, high = (round(mm * PX) for mm in std.FACE_MM)
    y, x = np.mgrid[0:high, 0:wide]
    band = np.abs(((x + y) / np.sqrt(2) / (0.65 * PX)) % 1.0 - 0.5) < 0.1
    rng = np.random.default_rng(seed)
    sheet = np.full((2 * MARGIN + len(KINDS) * (high + GAP), 2 * MARGIN + wide), 40.0)
    boxes = {}
    for i, (label, add) in enumerate(KINDS.items()):
        top = MARGIN + i * (high + GAP)
        sheet[top:top + high, MARGIN:MARGIN + wide] = 150 + add * band + rng.normal(0, 1, (high, wide))
        boxes[label] = [[MARGIN, top], [MARGIN + wide, top], [MARGIN + wide, top + high], [MARGIN, top + high]]
    img = Image.fromarray(np.dstack([sheet.clip(0, 255).astype("uint8")] * 3))
    if turned:
        img = img.transpose(Image.ROTATE_180)
        boxes = {k: [[img.width - a, img.height - b] for a, b in v] for k, v in boxes.items()}
    return img, boxes


@functools.cache
def _read():
    return X.analyse([shot(1), shot(2, True)])


def test_it_calls_over_flat_and_under():
    result, shots, _ = _read()
    assert {k: c["call"] for k, c in result["calls"].items()} == {"-9": X.UNDER, "-5": X.FLAT, "-3": X.FLAT, "0": X.OVER}, result
    assert result["flat"] == ["-5", "-3"]
    assert all(abs(s[k]["pitch_mm"] - 0.65) < 0.05 for s in shots for k in ("-9", "0"))


def _numbers(**kw):
    return {"total": 1.0, "skew": 0.0, "fault": ""} | kw


def test_a_call_needs_two_photos_that_agree():
    a = {"0": _numbers(total=3.0, skew=0.6), "-3": _numbers()}
    assert X.call([a, a])["0"]["call"] == X.OVER
    assert X.call([a, {"0": _numbers(total=1.2), "-3": _numbers()}])["0"] == {
        "call": X.NO_CALL, "why": "the photos disagree", "times_flattest": [3.0, 1.2], "skew": 0.3}
    glared = {"0": _numbers(fault="glare"), "-3": _numbers()}  # one usable tile has nothing to compare with
    assert {c["call"] for c in X.call([a, glared]).values()} == {X.NO_CALL}
    assert X.call([a, glared])["-3"]["why"] == "usable in 1 of 2 photos, needs 2"
    unclear = {"0": _numbers(total=3.0, skew=0.1), "-3": _numbers()}
    assert X.call([unclear, unclear])["0"]["call"] == X.ROUGH_ONLY


def test_the_faults():
    good = {"px_mm": 20.0, "clipped": 0.0, "median": 0.4}
    mid, size = [(100, 100), (900, 100), (900, 500), (100, 500)], (1000, 1000)
    assert X.fault(good, mid, size) == ""
    assert "too small" in X.fault(good | {"px_mm": 14.0}, mid, size)
    assert "glare" in X.fault(good | {"clipped": 0.04}, mid, size)
    assert "too dark" in X.fault(good | {"median": 0.001}, mid, size)
    assert "edge" in X.fault(good, [(20, 100), *mid[1:]], size)
    assert "edge" in X.fault(good, [*mid[:2], (900, 980), mid[3]], size)


def test_a_tilted_face_reads_the_same_as_a_straight_one():
    img, boxes = shot(1)
    w, h = img.size
    lean = [(0.15 * w, 0.1 * h), (0.85 * w, 0.1 * h), (w, 0.8 * h), (0, 0.8 * h)]  # where the photo's corners land
    rows, rhs = [], []
    for (u, v), (x, y) in zip([(0, 0), (w, 0), (w, h), (0, h)], lean):
        rows += [[u, v, 1, 0, 0, 0, -u * x, -v * x], [0, 0, 0, u, v, 1, -u * y, -v * y]]
        rhs += [x, y]
    m = np.append(np.linalg.solve(np.array(rows, float), np.array(rhs, float)), 1).reshape(3, 3)
    back = np.linalg.inv(m)
    tilted = img.transform((w, h), Image.PERSPECTIVE, tuple((back / back[2, 2]).ravel()[:8]), Image.BICUBIC)

    def land(p):
        a, b, c = m @ np.array([*p, 1.0])
        return a / c, b / c

    for k in ("-9", "0"):
        n = X.measure(tilted, [land(p) for p in boxes[k]])
        assert abs(n["pitch_mm"] - 0.65) < 0.05 and n["share"] > 0.7, (k, n["pitch_mm"], n["share"])
        assert (n["skew"] > X.SKEW) == (k == "0"), (k, n["skew"])


def test_the_tool_its_page_and_its_sheet():
    with _dirs() as d:
        (a, boxes), (b, turned) = shot(1), shot(2, True)
        a.save(d.up / "a.png")
        b.save(d.up / "b.png")
        r = tool.compare_flow_tile_photos([{"photo": "a.png", "tiles": boxes}, {"photo": "b.png", "tiles": turned}], filament="<b>x")
        assert r["flat"] == ["-5", "-3"] and [p["photo"] for p in r["photos"]] == ["a.png", "b.png"], r
        assert {"lines", "rest", "total", "skew", "pitch_mm", "px_mm", "clipped", "fault"} == set(r["photos"][0]["tiles"]["0"])
        page = Path(r["report_path"]).read_text()
        assert "ridges, over" in page and "<b>x" not in page and page.count("data:image/jpeg") == 10
        assert Image.open(r["sheet_path"]).width > 4 * 600
        for made in (r["report_path"], r["sheet_path"]):  # a name the server does not list is never served
            assert public_url.generated_file(Path(made).name) == Path(made), made
        one = {"photo": "a.png", "tiles": boxes}
        for photos, want in (([one], "2 to 6"), ([one, one], "listed twice"), ([one, {"photo": "b.png"}], "each photo is"),
                             ([one, {"photo": "no.png", "tiles": boxes}], "no file named"), ("a.png", "2 to 6"),
                             ([one, {"photo": "b.png", "tiles": {"0": [0, 0, 9, 9]}}], "two or more tiles")):
            assert want in tool.compare_flow_tile_photos(photos)["error"], want


def test_the_skill_page_states_the_codes_own_numbers():
    for want in (f"| {X.PX_MM_MIN:g} pixels per mm or more |", f"over {X.MAX_CLIP * 100:g}% blown out", f"outer {X.EDGE * 100:g}% of the frame",
                 f"at least {X.ROUGH:g} times the flattest", f"+{X.SKEW:g} or more is over, -{X.SKEW:g} or less is under",
                 f"flat to {X.PXMM} pixels per mm", f"{X.STRETCH * 100:g}% darker", f"{X.STRETCH * 100:g}% brighter",
                 *(f"| `{c}` |" for c in (X.FLAT, X.OVER, X.UNDER, X.ROUGH_ONLY, X.NO_CALL))):
        assert want in DOC, want
    assert "compare_flow_tile_photos(" in DOC and not re.search(r"pixel phone|adb", DOC, re.I)


if __name__ == "__main__":
    import traceback

    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and isinstance(fn, types.FunctionType):
            try:
                fn()
                print(f"ok   {name}")
            except Exception:
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
