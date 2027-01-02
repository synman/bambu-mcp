"""camera/bed_area.py: which failure-detector boxes lie on or above the build plate.

Run: .venv/bin/python3 run_tests.py test_bed_area.py
"""

import math
import random

from camera import bed_area as ba
from camera import plate_view as pv

H2D = "Bambu Lab H2D"
PIC = (1680, 1080)
HALF = (840, 540)
NAN = float("nan")
PLATE_W, PLATE_D, TRAVEL = 350.0, 320.0, 325.0  # the H2D plate, worked out here and not read from PLATES
HEIGHTS = (1, 7, 50, 137, 150, 290, 325)


def _proj(x, y, up, h):
    return pv.view(H2D).project(x, y, up, h)


def _plate_grid():
    return [(float(x), float(y)) for x in range(0, 351, 50) for y in [*range(0, 301, 50), 320]]


def _pic_grid(step=40):
    return [(float(u), float(v)) for u in range(0, PIC[0] + 1, step) for v in range(0, PIC[1] + 1, step)]


def _sides():
    corners = ((0.0, 0.0), (PLATE_W, 0.0), (PLATE_W, PLATE_D), (0.0, PLATE_D))
    return list(zip(corners, (*corners[1:], corners[0])))


def _outside_px(p, outline):
    """0 inside the outline, else the distance to its nearest edge."""
    edges = list(zip(outline, (*outline[1:], outline[0])))
    if all(ba._turn(a, b, p) >= 0 for a, b in edges):
        return 0.0
    return min(ba._segment_distance(p, a, b) for a, b in edges)


def test_no_fit_or_plate_entry_gives_no_area():
    assert ba.area(None) is None
    assert ba.area("") is None
    assert ba.area("Some Other Printer") is None


def test_row_no_area_keeps_the_box():
    assert ba.on_bed(840, 5, None, PIC)
    assert ba.on_bed(840, 5, "Some Other Printer", PIC)


def test_row_non_finite_point_or_bad_frame_keeps_the_box():
    assert ba.on_bed(NAN, 500, H2D, PIC)
    assert ba.on_bed(500, math.inf, H2D, PIC)
    for frame in ((0, 1080), (1680, -1), (1680,), (NAN, 1080), ("1680", "1080"), None, (1680, 1080, 1)):
        assert ba.on_bed(840, 5, H2D, frame), frame


def test_row_frame_shape_off_by_over_one_percent_keeps_the_box():
    assert ba.on_bed(840, 5, H2D, (1000, 1000))
    assert not ba.on_bed(840, 5, H2D, PIC)
    assert ba.on_bed(840, 5, H2D, (1680, 1080 / 1.02))
    assert not ba.on_bed(840, 5, H2D, (1680, 1080 * 1.005))


def test_row_point_inside_the_outline_keeps_the_box():
    for h in (1, 150, 325):
        u, v = _proj(175, 160, h / 2, h)
        assert ba.on_bed(u, v, H2D, PIC), h


def test_the_margin_is_60_px_in_and_out_at_every_edge():
    outline = ba.area(H2D)
    n = len(outline)
    for i in range(n):
        (ax, ay), (bx, by) = outline[i], outline[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        length = math.hypot(dx, dy)
        nx, ny = dy / length, -dx / length  # outward: the hull runs counter-clockwise
        mx, my = (ax + bx) / 2, (ay + by) / 2
        assert ba.on_bed(mx + 59 * nx, my + 59 * ny, H2D, PIC), i
        assert not ba.on_bed(mx + 61 * nx, my + 61 * ny, H2D, PIC), i


def test_the_outline_holds_the_plate_and_the_space_above_at_every_bed_height():
    outline = ba.area(H2D)
    worst = 0.0
    for h in range(0, int(TRAVEL) + 1, 5):
        for (ax, ay), (bx, by) in _sides():
            steps = round(math.hypot(bx - ax, by - ay) / 5)
            for i in range(steps + 1):
                x, y = ax + (bx - ax) * i / steps, ay + (by - ay) * i / steps
                for up in (0.0, float(h)):
                    worst = max(worst, _outside_px(_proj(x, y, up, h), outline))
    assert worst <= 6.0, worst


def test_each_picture_corner_and_the_top_middle_is_left_out():
    for u, v in ((0, 0), (1680, 0), (0, 1080), (1680, 1080), (840, 5)):
        assert not ba.on_bed(u, v, H2D, PIC), (u, v)


def test_plate_and_the_space_above_keep_their_boxes_at_each_height():
    for h in HEIGHTS:
        for x, y in _plate_grid():
            for up in (0.0, h / 2, float(h)):
                u, v = _proj(x, y, up, h)
                assert ba.on_bed(u, v, H2D, PIC), (h, x, y, up)


def test_a_half_size_frame_gives_the_same_answer():
    for u, v in _pic_grid(80):
        assert ba.on_bed(u / 2, v / 2, H2D, HALF) == ba.on_bed(u, v, H2D, PIC), (u, v)


def test_a_hull_holds_every_point_it_was_built_from():
    rng = random.Random(7)
    pts = [(rng.uniform(-200, 900), rng.uniform(-100, 1200)) for _ in range(300)]
    hull = ba._convex_hull(pts)
    assert set(hull) <= set(pts)
    for p in pts:
        for i in range(len(hull)):
            assert ba._turn(hull[i], hull[(i + 1) % len(hull)], p) >= -1e-9, (p, i)


def test_the_hull_keeps_corners_only():
    pts = [(0, 0), (1, 0), (2, 0), (2, 2), (0, 2), (0, 1)]
    assert sorted(ba._convex_hull(pts)) == [(0, 0), (0, 2), (2, 0), (2, 2)]


def test_an_unknown_or_missing_model_never_drops_a_box():
    for model in ("Some Other Printer", None, ""):
        for u, v in _pic_grid():
            assert ba.on_bed(u, v, model, PIC), (model, u, v)


def test_a_zero_frame_height_keeps_the_box():
    assert ba.on_bed(840, 5, H2D, (1680, 0))


def test_a_frame_given_as_a_list_is_checked_like_a_tuple():
    assert not ba.on_bed(840, 5, H2D, [1680, 1080])


def test_a_plate_with_no_lens_fit_gives_no_area_and_keeps_the_box():
    ba.PLATES["Test Plate"] = (PLATE_W, PLATE_D, TRAVEL)
    try:
        assert ba.area("Test Plate") is None
        assert ba.on_bed(840, 5, "Test Plate", PIC)
    finally:
        del ba.PLATES["Test Plate"]


def test_a_lens_fit_with_no_plate_gives_no_area_and_keeps_the_box():
    pv.VIEWS["Test Fit"] = pv.view(H2D)
    try:
        assert ba.area("Test Fit") is None
        assert ba.on_bed(840, 5, "Test Fit", PIC)
    finally:
        del pv.VIEWS["Test Fit"]


def test_the_outline_is_worked_out_once_per_model():
    calls = []
    real = pv.View.project

    def counting(self, *args, **kwargs):
        calls.append(1)
        return real(self, *args, **kwargs)

    ba._outline.cache_clear()
    pv.View.project = counting
    try:
        ba.on_bed(840, 5, H2D, PIC)
        first = len(calls)
        ba.on_bed(840, 5, H2D, PIC)
        assert first > 0 and len(calls) == first, (first, len(calls))
    finally:
        pv.View.project = real


def test_changing_the_area_list_changes_nothing_in_the_next_call():
    got = ba.area(H2D)
    before = list(got)
    got.clear()
    got.append((0.0, 0.0))
    assert ba.area(H2D) == before


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
