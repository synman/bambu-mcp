"""camera/plate_view.py: the H2D lens fit against its reference values, and the tile placement over it.

Run directly (no pytest needed):  .venv/bin/python3 test_plate_view.py
"""

import dataclasses
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from camera import plate_view as pv  # noqa: E402

H2D = "Bambu Lab H2D"
AREA = (25.0, 0.0, 325.0, 320.0)
NINE = [(69.0, 112.0), (99.0, 80.0), (51.0, 144.0), (111.0, 112.0), (93.0, 144.0),
        (121.0, 48.0), (51.0, 176.0), (141.0, 80.0), (93.0, 176.0)]


def _near(got, want, tol, what):
    assert abs(got - want) <= tol, (what, got, want)


def _rects(centres, size=(40.0, 30.0)):
    return [(x, y, size[0], size[1]) for x, y in centres]


def test_the_fit_projects_to_its_reference_pixels():
    v = pv.view(H2D)
    cases = (
        ((64, 110, 2.1, 99.05), (696.0, 984.6), (5.438, 3.322, 135.8), 3.915, 198.6),
        ((175, 160, 2.1, 99.05), (859.9, 720.6), (3.572, 1.556, 126.7), 2.550, 297.4),
        ((175, 160, 0, 99.05), (859.4, 727.3), (3.561, 1.571, None), 2.543, 298.3),
        ((300, 300, 0, 99.05), (783.7, 537.8), (2.263, 0.631, None), 1.626, 471.7),
        ((64, 110, 2.1, 60.0), (697.7, 809.2), (6.107, 3.070, None), 4.396, 175.7),
        ((175, 160, 0, 0.9), (879.8, 372.7), (3.939, 0.483, None), 2.802, 269.8),
    )
    for (x, y, up, gap), (u, w), scale, line, dist in cases:
        got = v.project(x, y, up, gap)
        _near(got[0], u, 0.5, ("u", x, y, up, gap))
        _near(got[1], w, 0.5, ("v", x, y, up, gap))
        best, worst, angle = v.scale(x, y, up, gap)
        _near(best, scale[0], 0.01, "best")
        _near(worst, scale[1], 0.01, "worst")
        if scale[2] is not None:
            _near(angle, scale[2], 0.5, "angle")
        _near(v.line_px(x, y, 0.72, 45, up, gap), line, 0.01, "line_px")
        _near(v.distance(x, y, up, gap), dist, 0.5, "distance")


def test_no_gap_means_the_fit_gap_and_the_end_gap_is_the_stock_rule():
    v = pv.view(H2D)
    assert v.project(175, 160, 2.1, None) == v.project(175, 160, 2.1, 99.05)
    assert v.scale(64, 110, 2.1) == v.scale(64, 110, 2.1, 99.05)
    assert v.end_gap(2.1) == 99.05 and v.end_gap(0.0) == 98.0


def test_box_is_the_projection_rounded_in_order():
    v = pv.view(H2D)
    corners = [(64, 110), (104, 110), (104, 140), (64, 140)]
    assert v.box(corners, 2.1, 99.05) == [[round(v.project(x, y, 2.1, 99.05)[0], 1),
                                           round(v.project(x, y, 2.1, 99.05)[1], 1)] for x, y in corners]


def test_seen_needs_the_picture_and_the_near_limit():
    v = pv.view(H2D)
    assert v.seen([(175, 160)])
    assert not v.seen([(20, 20)], 0, 20)
    assert not v.seen([(-400, 300)])
    assert not v.seen([(175, 160), (-400, 300)])


def test_place_puts_nine_tiles_where_the_camera_sees_them_best():
    v = pv.view(H2D)
    got = v.place([(40.0, 30.0)] * 9, AREA, 2.1, 0.72, 45.0)
    assert got == NINE, got
    lines = [v.line_px(x, y, 0.72, 45.0, 2.1, 99.05) for x, y in got]
    assert min(lines) >= 2.99 and max(lines) <= 3.85, lines
    centred = [(175 + dx, 160 + dy) for dx in (-42, 0, 42) for dy in (-32, 0, 32)]
    assert min(v.line_px(x, y, 0.72, 45.0, 2.1, 99.05) for x, y in centred) < 2.3


def test_placed_tiles_keep_their_gap_and_their_edge():
    v = pv.view(H2D)
    rects = _rects(v.place([(40.0, 30.0)] * 9, AREA, 2.1, 0.72, 45.0))
    for i, (x, y, w, d) in enumerate(rects):
        assert x - w / 2 >= AREA[0] + 5 and x + w / 2 <= AREA[2] - 5, rects[i]
        assert y - d / 2 >= AREA[1] + 5 and y + d / 2 <= AREA[3] - 5, rects[i]
        for ox, oy, ow, od in rects[i + 1:]:
            assert abs(x - ox) >= (w + ow) / 2 + 2 or abs(y - oy) >= (d + od) / 2 + 2, (rects[i], (ox, oy))
        for corner in ((x - w / 2, y - d / 2), (x + w / 2, y + d / 2), (x - w / 2, y + d / 2), (x + w / 2, y - d / 2)):
            assert v.seen([corner], 2.1, 99.05), corner


def test_place_takes_a_tenth_tile_at_the_next_best_spot():
    v = pv.view(H2D)
    got = v.place([(40.0, 30.0)] * 10, AREA, 2.1, 0.72, 45.0)
    assert got == NINE + [(135.0, 144.0)], got


def test_an_avoid_zone_moves_the_tiles():
    v = dataclasses.replace(pv.view(H2D), avoid=((60.0, 100.0, 80.0, 125.0),))
    got = v.place([(40.0, 30.0)] * 9, AREA, 2.1, 0.72, 45.0)
    assert got is not None and got[0] != (69.0, 112.0)
    for x, y in got:
        assert not (x - 20 <= 80.0 and x + 20 >= 60.0 and y - 15 <= 125.0 and y + 15 >= 100.0), (x, y)


def test_place_returns_none_when_the_area_is_too_small():
    assert pv.view(H2D).place([(40.0, 30.0)], (25.0, 0.0, 60.0, 30.0), 2.1, 0.72, 45.0) is None


def test_the_view_lookup_knows_only_the_fitted_model():
    assert isinstance(pv.view(H2D), pv.View)
    assert pv.view("Some Other Printer") is None
    assert pv.view("") is None and pv.view(None) is None


def _best_by_loop(v, w, d, area, height, gap, score_height):
    """The centre a plain loop picks: the best score at score_height on the 2 mm grid, then the first spot that fits."""
    x0, y0, x1, y1 = area
    xs = [x0 + 2.0 * i for i in range(int((x1 - x0) / 2.0 + 1e-9) + 1)]
    ys = [y0 + 2.0 * j for j in range(int((y1 - y0) / 2.0 + 1e-9) + 1)]
    ranked = sorted(((v.line_px(x, y, 0.72, 45.0, score_height, gap), x, y) for x in xs for y in ys),
                    key=lambda c: (-round(c[0], 6), c[1], c[2]))
    for _, x, y in ranked:
        inside = x0 + 5 + w / 2 <= x <= x1 - 5 - w / 2 and y0 + 5 + d / 2 <= y <= y1 - 5 - d / 2
        corners = [(x - w / 2, y - d / 2), (x + w / 2, y - d / 2), (x + w / 2, y + d / 2), (x - w / 2, y + d / 2)]
        if inside and v.seen(corners, height, gap):
            return x, y
    raise AssertionError("no spot fits")


def test_the_second_radial_term_is_fitted():
    v = pv.view(H2D)
    for (x, y), (u, w) in (((340, 10), (1430.8, 687.1)), ((300, 20), (1395.9, 717.3))):
        got = v.project(x, y, 0.0, 99.05)
        _near(got[0], u, 0.5, ("u", x, y))
        _near(got[1], w, 0.5, ("v", x, y))


def test_a_rectangle_keeps_the_edge_in_y_and_in_x():
    v = pv.view(H2D)
    assert v.place([(40.0, 30.0)], (25.0, 0.0, 325.0, 40.0), 2.1, 0.72, 45.0) == [(137.0, 20.0)]
    assert v.place([(40.0, 30.0)], (25.0, 0.0, 85.0, 320.0), 2.1, 0.72, 45.0) == [(55.0, 124.0)]


def test_no_gap_uses_the_end_gap_of_the_height():
    v = pv.view(H2D)
    sizes = [(40.0, 30.0)]
    default = v.place(sizes, AREA, 30.0, 0.72, 45.0)
    assert default == [(71.0, 120.0)], default
    assert default == v.place(sizes, AREA, 30.0, 0.72, 45.0, gap=113.0)
    assert default != v.place(sizes, AREA, 30.0, 0.72, 45.0, gap=99.05)


def test_the_score_is_taken_at_the_tile_height():
    v = pv.view(H2D)
    area = (25.0, 260.0, 325.0, 320.0)
    at_height = _best_by_loop(v, 40.0, 30.0, area, 30.0, 113.0, 30.0)
    at_floor = _best_by_loop(v, 40.0, 30.0, area, 30.0, 113.0, 0.0)
    assert at_height == (99.0, 280.0) and at_floor == (97.0, 280.0), (at_height, at_floor)
    assert v.place([(40.0, 30.0)], area, 30.0, 0.72, 45.0) == [at_height]


def test_pixels_come_back_as_plain_numbers_a_json_answer_can_hold():
    import json
    v = pv.view("Bambu Lab H2D")
    u, w = v.project(64, 110, 2.1)
    assert type(u) is float and type(w) is float, (type(u), type(w))
    box = v.box([(49.0, 97.0), (89.0, 97.0)], 2.1)
    assert all(type(n) is float for corner in box for n in corner), box
    assert json.loads(json.dumps(box)) == box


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
