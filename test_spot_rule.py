"""Tests for camera/spot_rule.py: the first-look and last-look answers for one marked spot."""
from __future__ import annotations

import random
from collections import Counter
from statistics import median

from camera.spot_rule import FULL_WIDTH, counts, first_look, fit_line, last_look, misses

W = 1920.0
HALF = 960.0
SIX = [1000.0, 1100.0, 1200.0, 1300.0, 1400.0, 1500.0]


def _seen(anchor, spot):
    return {"mark": "seen", "spot": spot, "anchor": anchor}


def _clear(anchor=None):
    return {"mark": "clear", "spot": None, "anchor": anchor}


def _hidden(anchor=None):
    return {"mark": "hidden", "spot": None, "anchor": anchor}


def _line_rows(anchor_xs, slope=1, height=0, y=250.0):
    """Seen rows with spot_x = slope * anchor_x + height. Integer slope and height keep the arithmetic exact."""
    return [_seen([float(x), y], [float(slope * x + height), y]) for x in anchor_xs]


def _ratio_rows(anchor_xs, num, den):
    """Seen rows with spot_x = anchor_x * num // den, so the slope is exactly num / den."""
    return [_seen([float(x), 250.0], [float(x * num // den), 250.0]) for x in anchor_xs]


def _runs(rows, size):
    return [rows[i:i + size] for i in range(len(rows) - size + 1)]


def _half(rows):
    def half(p):
        return None if p is None else [p[0] / 2, p[1] / 2]

    return [{"mark": r["mark"], "spot": half(r["spot"]), "anchor": half(r["anchor"])} for r in rows]


def _replay(first, last, width=W, wait=300.0, late=60.0):
    """Every 12-row first look of `first` against every 4-row last look of `last`.

    A first look that ends before a last look is counted once, as its own answer.
    """
    out = Counter()
    for first_window in _runs(first, 12):
        answer = first_look(first_window, width)
        if answer[1] != "look_again":
            out[answer] += 1
            continue
        for last_window in _runs(last, 4):
            out[last_look(last_window, first_window, width, wait, late)] += 1
    return out


# The marks of a real case, copied as numbers. One shared anchor per row. A spot is None when hidden or clear.
# Row: (anchor, (glare mark, glare spot), (real mark, real spot)).
FIRST_SET = [
    ((1385, 250), ("seen", (1492, 282)), ("seen", (1234, 219))),
    ((1450, 257), ("seen", (1565, 291)), ("seen", (1285, 222))),
    ((1418, 254), ("seen", (1530, 286)), ("seen", (1263, 221))),
    ((1386, 250), ("hidden", None), ("seen", (1231, 219))),
    ((1395, 251), ("seen", (1496, 282)), ("seen", (1244, 220))),
    ((1294, 243), ("hidden", None), ("seen", (1158, 215))),
    ((1183, 237), ("hidden", None), ("hidden", None)),
    ((1132, 236), ("seen", (1165, 261)), ("hidden", None)),
    ((991, 235), ("seen", (962, 259)), ("hidden", None)),
    ((1001, 235), ("seen", (984, 259)), ("hidden", None)),
    ((932, 235), ("seen", (876, 261)), ("hidden", None)),
    ((1019, 234), ("seen", (1008, 258)), ("seen", (927, 215))),
    ((980, 235), ("hidden", None), ("seen", (929, 212))),
    ((903, 235), ("seen", (852, 261)), ("hidden", None)),
    ((1005, 235), ("hidden", None), ("hidden", None)),
    ((1041, 235), ("seen", (1040, 259)), ("seen", (971, 213))),
    ((1094, 235), ("seen", (1109, 259)), ("seen", (1016, 213))),
    ((1198, 239), ("hidden", None), ("seen", (1073, 215))),
    ((1259, 242), ("hidden", None), ("hidden", None)),
]
LAST_SET = [
    ((1562, 270), ("clear", None), ("seen", (1384, 230))),
    ((1570, 273), ("clear", None), ("seen", (1393, 231))),
    ((1557, 269), ("clear", None), ("seen", (1383, 231))),
    ((1543, 267), ("clear", None), ("seen", (1363, 231))),
    ((1560, 269), ("clear", None), ("seen", (1377, 231))),
    ((1541, 267), ("clear", None), ("seen", (1367, 229))),
    ((1318, 247), ("clear", None), ("seen", (1006, 226))),
    ((1367, 248), ("clear", None), ("seen", (983, 229))),
    ((1529, 265), ("clear", None), ("seen", (1350, 228))),
    ((1503, 262), ("clear", None), ("seen", (1330, 225))),
    ((1509, 263), ("clear", None), ("seen", (1342, 227))),
    ((1429, 254), ("clear", None), ("seen", (1276, 222))),
    ((1472, 259), ("clear", None), ("seen", (1301, 224))),
    ((1495, 261), ("clear", None), ("seen", (1330, 226))),
]


def _rows_of(table, which):
    return [
        {"mark": row[which][0], "spot": None if row[which][1] is None else list(row[which][1]), "anchor": list(row[0])}
        for row in table
    ]


GLARE_FIRST = _rows_of(FIRST_SET, 1)
REAL_FIRST = _rows_of(FIRST_SET, 2)
GLARE_LAST = _rows_of(LAST_SET, 1)
REAL_LAST = _rows_of(LAST_SET, 2)
GLARE_PINNED = [dict(r, spot=[1000.0, 260.0]) if r["mark"] == "seen" else r for r in GLARE_FIRST]

FIRST = _line_rows(SIX)
ON = _line_rows([1050, 1150, 1250, 1350])


# ---- helpers: counts, fit_line, misses ----

def test_counts_ignores_hidden_rows():
    rows = [_seen([1000.0, 250.0], [1000.0, 250.0]), _clear(), _hidden([1100.0, 250.0]), _seen(None, None)]
    assert counts(rows) == (2, 1)


def test_fit_line_recovers_slope_and_height():
    assert fit_line(_line_rows(SIX, slope=2, height=7), W) == (2.0, 7.0)


def test_fit_line_needs_four_pairs():
    assert fit_line(_line_rows(SIX[:3]), W) is None
    assert fit_line(_line_rows(SIX[:4]), W) is not None


def test_fit_line_takes_the_median_over_every_combination_spread_apart():
    # Slopes of the 100-apart combinations are 2, 0, 0; of the 200- and 300-apart ones 1, 0, 2/3.
    # The median of all six (spread 100 or more) is 1/3. Excluding the exactly-100 ones would give 2/3.
    rows = [
        _seen([1000.0, 250.0], [1000.0, 250.0]),
        _seen([1100.0, 250.0], [1200.0, 250.0]),
        _seen([1200.0, 250.0], [1200.0, 250.0]),
        _seen([1300.0, 250.0], [1200.0, 250.0]),
    ]
    assert abs(fit_line(rows, W)[0] - 1 / 3) < 1e-9


def test_pairs_come_only_from_seen_rows_with_both_points():
    good = _line_rows([1000, 1100, 1200, 1300])
    far = [
        {"mark": mark, "spot": [2.0 * x, 250.0], "anchor": [x, 250.0]}
        for mark, x in (("clear", 1000.0), ("clear", 1100.0), ("clear", 1200.0),
                        ("hidden", 1300.0), ("hidden", 1400.0), ("hidden", 1500.0))
    ]
    assert misses(good + far, (1.0, 0.0)) == [0.0] * 4
    assert fit_line(good + far, W) == (1.0, 0.0)
    no_anchor = {"mark": "seen", "spot": [1400.0 + 300.0, 250.0], "anchor": None}
    no_spot = {"mark": "seen", "spot": None, "anchor": [1400.0, 250.0]}
    for extra in (no_anchor, no_spot):
        assert misses(good + [extra], (1.0, 0.0)) == [0.0] * 4
        assert fit_line(good + [extra], W) == (1.0, 0.0)


def test_misses_gives_one_distance_per_pair():
    rows = [_seen([1000.0, 250.0], [1000.0, 250.0]), _seen([1100.0, 250.0], [1105.0, 250.0])]
    assert misses(rows, (1.0, 0.0)) == [0.0, 5.0]


# ---- first look: one test per table row, each edge and just past it ----

def test_first_too_few_frames_edge():
    assert first_look(_line_rows(SIX[:5]), W) == ("could_not_tell", "too_few_frames")
    assert first_look(_line_rows(SIX), W) == (None, "look_again")


def test_first_not_there_edge():
    four_of_six = _line_rows(SIX[:4]) + [_clear(), _clear()]
    assert first_look(four_of_six, W) == (None, "look_again")
    three_of_six = _line_rows(SIX[:3]) + [_clear() for _ in range(3)]
    assert first_look(three_of_six, W) == ("not_confirmed", "not_there")


def test_first_nothing_moved_edges():
    three_pairs = _line_rows(SIX[:3]) + [_seen(None, [1000.0, 250.0]) for _ in range(3)]
    assert first_look(three_pairs, W) == ("could_not_tell", "nothing_moved")
    four_pairs = _line_rows(SIX[:4]) + [_seen(None, [1000.0, 250.0]) for _ in range(2)]
    assert first_look(four_pairs, W) == (None, "look_again")


def test_first_nothing_moved_spread_edge():
    assert first_look(_line_rows([1000, 1500, 1550, 1560, 1600, 2000]), W) == (None, "look_again")
    assert first_look(_line_rows([1000, 1500, 1550, 1560, 1599, 2000]), W) == ("could_not_tell", "nothing_moved")


def test_first_nothing_moved_still_bed_anchor_alone_wrong():
    anchors = [1000.0] * 11 + [1150.0]
    rows = [_seen([a, 250.0], [1000.0, 250.0]) for a in anchors]
    assert first_look(rows, W) == ("could_not_tell", "nothing_moved")


def test_first_nothing_moved_still_bed_both_points_wrong():
    anchors = [1000.0] * 11 + [1150.0]
    spots = [1000.0] * 11 + [1150.0]
    rows = [_seen([a, 250.0], [s, 250.0]) for a, s in zip(anchors, spots)]
    assert first_look(rows, W) == ("could_not_tell", "nothing_moved")


def test_first_stays_in_the_picture_edge():
    at_point_three = _ratio_rows(SIX, 3, 10)
    assert fit_line(at_point_three, W)[0] == 0.3
    assert first_look(at_point_three, W) == ("could_not_tell", "unclear_motion")
    just_under = _ratio_rows(SIX, 29, 100)
    assert first_look(just_under, W) == ("not_confirmed", "stays_in_the_picture")


def test_first_unclear_motion_slope_edges():
    assert first_look(_ratio_rows(SIX, 1, 2), W) == (None, "look_again")
    assert first_look(_ratio_rows(SIX, 49, 100), W) == ("could_not_tell", "unclear_motion")
    assert first_look(_ratio_rows(SIX, 2, 1), W) == (None, "look_again")
    assert first_look(_ratio_rows(SIX, 201, 100), W) == ("could_not_tell", "unclear_motion")


def test_first_unclear_motion_fit_ratio_edge():
    anchors = [1000.0 + 100 * i for i in range(10)]
    two_off = [_seen([a, 250.0], [a + (200.0 if i >= 8 else 0.0), 250.0]) for i, a in enumerate(anchors)]
    assert first_look(two_off, W) == (None, "look_again")
    three_off = [_seen([a, 250.0], [a + (200.0 if i >= 7 else 0.0), 250.0]) for i, a in enumerate(anchors)]
    assert first_look(three_off, W) == ("could_not_tell", "unclear_motion")


def test_first_adjacent_too_few_and_not_there():
    rows = _line_rows(SIX[:2]) + [_clear() for _ in range(3)]
    assert first_look(rows, W) == ("could_not_tell", "too_few_frames")


def test_first_adjacent_not_there_and_nothing_moved():
    rows = [_seen(None, None) for _ in range(3)] + [_clear() for _ in range(3)]
    assert first_look(rows, W) == ("not_confirmed", "not_there")


def test_first_adjacent_stays_and_unclear_motion():
    assert first_look(_ratio_rows(SIX, 1, 4), W) == ("not_confirmed", "stays_in_the_picture")


def test_first_adjacent_unclear_motion_and_look_again():
    assert first_look(_ratio_rows(SIX, 2, 5), W) == ("could_not_tell", "unclear_motion")


# ---- last look: one test per table row, each edge and just past it ----

def test_last_too_soon_edge():
    assert last_look(ON, FIRST, W, 299.9, 180.0) == ("could_not_tell", "too_soon")
    assert last_look(ON, FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def test_last_stale_edge():
    assert last_look(ON, FIRST, W, 300.0, 180.1) == ("could_not_tell", "stale")
    assert last_look(ON, FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def test_last_too_few_frames_edge():
    assert last_look(ON[:1], FIRST, W, 300.0, 180.0) == ("could_not_tell", "too_few_frames")
    assert last_look(ON[:2], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def test_last_gone_edge():
    assert last_look([_clear(), _clear()] + ON[:2], FIRST, W, 300.0, 180.0) == ("not_confirmed", "gone")
    assert last_look([_clear(), _clear()] + ON[:1], FIRST, W, 300.0, 180.0) == ("not_confirmed", "gone")


def test_last_mixed_edge():
    assert last_look([_clear()] + ON[:2], FIRST, W, 300.0, 180.0) == ("could_not_tell", "mixed")
    assert last_look([_clear()] + ON, FIRST, W, 300.0, 180.0) == ("could_not_tell", "mixed")


def test_last_no_anchor_edge():
    no_pairs = [_seen(None, [1050.0, 250.0]), _seen([1150.0, 250.0], None)]
    assert last_look(no_pairs, FIRST, W, 300.0, 180.0) == ("could_not_tell", "no_anchor")
    one_pair = [_seen([1050.0, 250.0], [1050.0, 250.0]), _seen(None, [1150.0, 250.0])]
    assert last_look(one_pair, FIRST, W, 300.0, 180.0) == ("could_not_tell", "no_anchor")
    two_pairs = [_seen([1050.0, 250.0], [1050.0, 250.0]), _seen([1150.0, 250.0], [1150.0, 250.0])]
    assert last_look(two_pairs, FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def _off(x, offset):
    return _seen([float(x), 250.0], [float(x) + offset, 250.0])


def test_last_another_place_two_pairs():
    assert last_look([ON[0], _off(1150, 100)], FIRST, W, 300.0, 180.0) == ("could_not_tell", "another_place")
    assert last_look(ON[:2], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def test_last_another_place_fit_edge_at_thirty_px():
    assert last_look([ON[0], _off(1150, 30)], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")
    assert last_look([ON[0], _off(1150, 31)], FIRST, W, 300.0, 180.0) == ("could_not_tell", "another_place")


def test_last_another_place_three_pairs():
    assert last_look([ON[0], ON[1], _off(1250, 100)], FIRST, W, 300.0, 180.0) == (
        "could_not_tell", "another_place")
    assert last_look(ON[:3], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def test_last_another_place_four_pairs_needs_three():
    two_fit = [ON[0], ON[1], _off(1250, 100), _off(1350, 100)]
    assert last_look(two_fit, FIRST, W, 300.0, 180.0) == ("could_not_tell", "another_place")
    three_fit = [ON[0], ON[1], ON[2], _off(1350, 100)]
    assert last_look(three_fit, FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")


def test_last_refuses_a_first_set_that_is_not_look_again():
    five_seen = _line_rows(SIX[:5])
    try:
        last_look(ON, five_seen, W, 300.0, 180.0)
    except ValueError:
        return
    raise AssertionError("last_look must raise ValueError when the first look is not look_again")


def test_last_adjacent_too_soon_and_stale():
    assert last_look(ON, FIRST, W, 100.0, 200.0) == ("could_not_tell", "too_soon")


def test_last_adjacent_stale_and_too_few():
    assert last_look(ON[:1], FIRST, W, 300.0, 200.0) == ("could_not_tell", "stale")


def test_last_adjacent_too_few_and_gone():
    assert last_look([_clear()], FIRST, W, 300.0, 180.0) == ("could_not_tell", "too_few_frames")


def test_last_adjacent_gone_and_mixed():
    assert last_look([_clear(), _clear()] + ON[:2], FIRST, W, 300.0, 180.0) == ("not_confirmed", "gone")


def test_last_adjacent_mixed_and_no_anchor():
    rows = [_clear(), _seen(None, [1050.0, 250.0]), _seen([1150.0, 250.0], None)]
    assert last_look(rows, FIRST, W, 300.0, 180.0) == ("could_not_tell", "mixed")


def test_last_adjacent_no_anchor_and_another_place():
    rows = [_off(1150, 100), _seen(None, [1050.0, 250.0])]
    assert last_look(rows, FIRST, W, 300.0, 180.0) == ("could_not_tell", "no_anchor")


# ---- last look: up and down, a pair fits only when its spot y - anchor y is near the first look's median ----

def _drop(x, drop):
    """A seen row on the line at anchor x, whose spot sits `drop` px below its anchor (above when negative)."""
    return _seen([float(x), 250.0], [float(x), 250.0 + drop])


FIRST_FAR = FIRST[:5] + [_seen([1500.0, 250.0], [1500.0, 750.0])]


def test_up_and_down_limit_is_thirty_px_both_ways():
    assert last_look([ON[0], _drop(1150, 30)], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")
    assert last_look([ON[0], _drop(1150, 31)], FIRST, W, 300.0, 180.0) == ("could_not_tell", "another_place")
    assert last_look([ON[0], _drop(1150, -30)], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")
    assert last_look([ON[0], _drop(1150, -31)], FIRST, W, 300.0, 180.0) == ("could_not_tell", "another_place")


def test_up_and_down_reference_is_the_first_look_and_a_median():
    assert last_look([_drop(1050, 100), _drop(1150, 100)], FIRST, W, 300.0, 180.0) == (
        "could_not_tell", "another_place")
    assert last_look([ON[0], _drop(1150, 30)], FIRST_FAR, W, 300.0, 180.0) == ("confirmed", "still_there")
    assert last_look([ON[0], _drop(1150, 31)], FIRST_FAR, W, 300.0, 180.0) == ("could_not_tell", "another_place")


def test_up_and_down_one_of_four_fits_two_do_not():
    assert last_look(ON[:3] + [_drop(1350, 100)], FIRST, W, 300.0, 180.0) == ("confirmed", "still_there")
    assert last_look(ON[:2] + [_drop(1250, 100), _drop(1350, 100)], FIRST, W, 300.0, 180.0) == (
        "could_not_tell", "another_place")


def test_first_look_still_counts_x_only_when_spots_jump_in_y():
    jumped = [_seen([1000.0, 250.0], [1000.0, 550.0])] + FIRST[1:]
    assert first_look(jumped, W) == (None, "look_again")


def test_up_and_down_limit_is_fifteen_at_half_width():
    first, on = _half(FIRST), _half(ON)
    assert last_look([on[0], _seen([575.0, 125.0], [575.0, 140.0])], first, HALF, 300.0, 180.0) == (
        "confirmed", "still_there")
    assert last_look([on[0], _seen([575.0, 125.0], [575.0, 141.0])], first, HALF, 300.0, 180.0) == (
        "could_not_tell", "another_place")


def test_replay_real_mark_moved_300_px_down_confirms_nothing():
    moved = [dict(r, spot=[r["spot"][0], r["spot"][1] + 300.0]) if r["mark"] == "seen" else r for r in REAL_LAST]
    out = _replay(REAL_FIRST, moved)
    assert out[("confirmed", "still_there")] == 0
    assert not [key for key in out if key[0] == "not_confirmed"]


# ---- scale ----

def test_same_marks_at_half_width_give_same_answers():
    for first, last in ((GLARE_FIRST, GLARE_LAST), (REAL_FIRST, REAL_LAST), (REAL_LAST, REAL_FIRST)):
        assert _replay(first, last, W) == _replay(_half(first), _half(last), HALF)
    ratio = _ratio_rows(SIX, 201, 100)
    assert first_look(_half(ratio), HALF) == first_look(ratio, W)


# ---- still bed is covered above; replay counts below ----

def test_replay_false_spot_every_answer_is_gone():
    assert _replay(GLARE_FIRST, GLARE_LAST) == Counter({("not_confirmed", "gone"): 88})


def test_replay_false_spot_last_look_from_first_set():
    assert _replay(GLARE_FIRST, GLARE_FIRST) == Counter({
        ("confirmed", "still_there"): 108,
        ("could_not_tell", "too_few_frames"): 8,
        ("could_not_tell", "another_place"): 12,
    })
    assert _replay(GLARE_FIRST, GLARE_FIRST, wait=0.0) == Counter({("could_not_tell", "too_soon"): 128})


def test_replay_real_mark():
    assert _replay(REAL_FIRST, REAL_LAST) == Counter({
        ("confirmed", "still_there"): 24,
        ("could_not_tell", "another_place"): 9,
        ("could_not_tell", "too_few_frames"): 5,
    })


def test_replay_real_mark_with_sets_swapped():
    assert _replay(REAL_LAST, REAL_FIRST) == Counter({("could_not_tell", "unclear_motion"): 3})


def test_replay_false_spot_pinned_in_place():
    assert _replay(GLARE_PINNED, GLARE_LAST) == Counter({("not_confirmed", "stays_in_the_picture"): 8})


# ---- fuzz ----

def _random_rows(rng, n, slope, height, noise, on_line, drop):
    rows = []
    for _ in range(n):
        mark = rng.choices(["seen", "clear", "hidden"], weights=[8, 1, 1])[0]
        ax = rng.uniform(800.0, 1900.0)
        anchor = [ax, 250.0] if rng.random() < 0.97 else None
        spot = None
        if mark == "seen" and rng.random() < 0.95:
            if on_line and rng.random() < 0.9:
                spot = [slope * ax + height + rng.gauss(0.0, noise), 250.0 + drop + rng.gauss(0.0, noise)]
            else:
                spot = [rng.uniform(0.0, 1920.0), rng.uniform(0.0, 1080.0)]
        rows.append({"mark": mark, "spot": spot, "anchor": anchor})
    return rows


def _drops(rows):
    return [r["spot"][1] - r["anchor"][1] for r in rows
            if r["mark"] == "seen" and r["spot"] is not None and r["anchor"] is not None]


def test_fuzz_of_the_spot_rule():
    confirmed = 0
    failures = []
    for seed in range(20000):
        rng = random.Random(seed)
        slope = rng.uniform(-0.5, 3.0)
        height = rng.uniform(0.0, 800.0)
        noise = rng.choice([0.0, 5.0, 20.0, 60.0])
        drop = rng.uniform(-200.0, 200.0)
        first = _random_rows(rng, rng.randint(6, 12), slope, height, noise, True, drop)
        last_drop = drop if rng.random() < 0.85 else rng.uniform(-200.0, 200.0)
        last = _random_rows(rng, rng.randint(3, 6), slope, height, noise, rng.random() < 0.85, last_drop)
        # Most seeds take the timing the answer needs; the rest draw the whole range, so the refusals are tested too.
        wait = rng.uniform(300.0, 600.0) if rng.random() < 0.7 else rng.uniform(0.0, 600.0)
        late = rng.uniform(0.0, 180.0) if rng.random() < 0.7 else rng.uniform(0.0, 300.0)
        if first_look(first, W)[1] != "look_again":
            continue
        if last_look(last, first, W, wait, late) != ("confirmed", "still_there"):
            continue
        confirmed += 1
        seen_last, clear_last = counts(last)
        pairs = [r for r in last if r["mark"] == "seen" and r["spot"] is not None and r["anchor"] is not None]
        dist = misses(last, fit_line(first, W))
        ref = median(_drops(first))
        fit = sum(1 for d, r in zip(dist, pairs)
                  if d <= 30.0 and abs(r["spot"][1] - r["anchor"][1] - ref) <= 30.0)
        if clear_last or seen_last < 2 or wait < 300.0 or late > 180.0 or len(dist) < 2 or fit < min(len(dist), 3):
            failures.append(seed)
    assert confirmed >= 500, confirmed
    assert not failures, f"failing seeds: {failures[:10]} ({len(failures)} total)"
    assert confirmed >= 500, f"only {confirmed} seeds ended confirmed"


def _seen_at(anchor_x, spot_x):
    return {"mark": "seen", "anchor": [anchor_x, 100.0], "spot": [spot_x, 100.0]}


def test_a_pair_missing_the_line_by_exactly_thirty_pixels_fits_at_full_width_and_one_more_does_not():
    anchors = [400.0 + 100.0 * i for i in range(12)]
    edge = [_seen_at(a, a + d) for a, d in zip(anchors, [0.0] * 9 + [30.0, 200.0, 200.0])]
    beyond = [_seen_at(a, a + d) for a, d in zip(anchors, [0.0] * 9 + [31.0, 200.0, 200.0])]
    assert first_look(edge, FULL_WIDTH) == (None, "look_again")
    assert first_look(beyond, FULL_WIDTH) == ("could_not_tell", "unclear_motion")


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
