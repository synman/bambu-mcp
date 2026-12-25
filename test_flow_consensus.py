"""Repeat bursts, the line width, the strict narrow rule and the ambient light share.

Tiles are drawn here with known seams, so the right answer is known. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_flow_consensus.py
"""

import copy
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from photo import standard as std, tiles as T  # noqa: E402

LINE_MM = 0.4 * std.LINE_PER_NOZZLE


def face(open_, line_px=9.0, light=0.35, seam=0.05, seed=0):
    """A 40 x 20 mm tile face with 45 degree lines. `open_` is the share of each line pitch that is a dark seam."""
    wide, high = (round(line_px * mm / LINE_MM) for mm in std.FACE_MM)
    y, x = np.mgrid[0:high, 0:wide]
    phase = ((x + y) / np.sqrt(2) / line_px) % 1.0
    lum = np.where(phase < open_, seam, 1.0) * light
    lum = lum * (1 + np.random.default_rng(seed).normal(0, 0.01, lum.shape))
    s = np.clip(lum, 0, 1)
    s = np.where(s <= 0.0031308, s * 12.92, 1.055 * s ** (1 / 2.4) - 0.055)
    return (s * 255).round().astype("uint8")


def plate(faces, gap=20):
    high, wide = next(iter(faces.values())).shape
    sheet = np.full((gap + (high + gap) * len(faces), wide + 2 * gap), 40, "uint8")
    boxes = {}
    for i, (label, f) in enumerate(faces.items()):
        y = gap + i * (high + gap)
        sheet[y:y + high, gap:gap + wide] = f
        boxes[label] = [gap, y, gap + wide, y + high]
    return Image.fromarray(np.dstack([sheet] * 3)), boxes


# Best roughness 0.01 (tile 0). Tile 10 at 0.0312 sits in the 2.5x to 7.5x band; tile 15 at 0.0864 is above it.
NARROW = {"-10": face(0.4, light=0.7, seam=0.75), "0": face(0.0, light=0.7, seed=1), "5": face(0.02, light=0.7, seam=0.98, seed=2),
          "10": face(0.1, light=0.7, seam=0.9, seed=3), "15": face(0.2, light=0.7, seam=0.8, seed=4)}


def raises(exc, fn, *args):
    try:
        fn(*args)
    except exc as err:
        return str(err)
    raise AssertionError(f"no {exc.__name__} from {fn.__name__}{args}")


def dim(img, k):
    """The same picture with its linear light multiplied by k."""
    lin = std.to_linear(np.asarray(img, dtype=np.float64) / 255) * k
    s = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(np.clip(lin, 0, None), 1 / 2.4) - 0.055)
    return Image.fromarray((np.clip(s, 0, 1) * 255).round().astype("uint8"))


TEXTURE = Image.fromarray(np.random.default_rng(5).integers(60, 240, (80, 120, 3)).astype("uint8"))


def result(more_open, tiles, grade="full", leads="0", none_closed=False, trend=None, test_next=None, warnings=(), checks=None,
           left_out=None):
    """A hand-made analyse() result. tiles maps label to (score, noise)."""
    scored = {k: {"brightness": 0.3, "clipped": 0.0, "line_px": 8.0, "score": s, "noise": nz} for k, (s, nz) in tiles.items()}
    return {"grade": grade, "checks": checks if checks is not None else [{"check": "size", "ok": True, "detail": "8 pixels"}],
            "left_out": dict(left_out or {}), "measure": "roughness", "tiles": scored, "leads": leads, "none_closed": none_closed,
            "trend": trend, "test_next": test_next, "cannot_separate": [k for k in tiles if k not in more_open],
            "more_open": list(more_open), "warnings": list(warnings)}


def test_the_default_line_width_is_the_nozzle_default_and_a_wider_line_doubles_line_px():
    img, boxes = plate(NARROW | {"-5": face(0.4, seed=7)})
    base = T.analyse(img, boxes, 0.4)[0]
    assert T.analyse(img, boxes, 0.4, 0.0, 1.0)[0] == base
    assert T.analyse(img, boxes, 0.4, LINE_MM, 1.0)[0] == base
    wide = T.analyse(img, boxes, 0.4, 2 * LINE_MM, 1.0)[0]
    for k in base["tiles"]:
        assert abs(wide["tiles"][k]["line_px"] - 2 * base["tiles"][k]["line_px"]) <= 0.1, (k, base["tiles"][k], wide["tiles"][k])
    for bad in (0.05, 2.5, -1):
        assert "line_mm is the width" in raises(ValueError, T.analyse, img, boxes, 0.4, bad)


def test_strict_widens_the_closed_band_so_a_tile_inside_it_leaves_more_open():
    img, boxes = plate(NARROW)
    base = T.analyse(img, boxes, 0.4)[0]
    assert base["grade"] == "narrow" and base["more_open"] == ["-10", "10", "15"], base
    strict = T.analyse(img, boxes, 0.4, 0.0, std.AMBIENT_INFLATES)[0]
    best = min(v["score"] for v in base["tiles"].values())
    closed_under = max(T.CLOSED_WITHIN * std.AMBIENT_INFLATES * best, T.CLOSED_UNDER * std.AMBIENT_INFLATES)
    expected_open = [k for k in base["more_open"] if base["tiles"][k]["score"] > closed_under]
    assert strict["more_open"] == expected_open == ["-10", "15"], (strict["more_open"], expected_open)
    assert strict["cannot_separate"] == ["0", "5", "10"], strict["cannot_separate"]
    assert T.analyse(img, boxes, 0.4, 0.0, 1.0)[0] == base
    assert "strict is 1 or more" in raises(ValueError, T.analyse, img, boxes, 0.4, 0.0, 0.5)


def test_strict_multiplies_the_absolute_floor_when_the_floor_decides():
    flat = np.full(NARROW["0"].shape, round((1.055 * 0.7 ** (1 / 2.4) - 0.055) * 255), "uint8")
    img, boxes = plate({"-10": NARROW["-10"], "0": NARROW["0"], "5": flat})
    base = T.analyse(img, boxes, 0.4)[0]
    assert base["grade"] == "narrow", base["checks"]
    best = min(v["score"] for v in base["tiles"].values())
    mid = base["tiles"]["0"]["score"]
    assert T.CLOSED_WITHIN * best < T.CLOSED_UNDER and T.CLOSED_UNDER < mid < T.CLOSED_UNDER * std.AMBIENT_INFLATES, (best, mid)
    strict = T.analyse(img, boxes, 0.4, 0.0, std.AMBIENT_INFLATES)[0]
    floor = T.CLOSED_UNDER * std.AMBIENT_INFLATES
    expected_open = [k for k in base["more_open"] if base["tiles"][k]["score"] > max(T.CLOSED_WITHIN * std.AMBIENT_INFLATES * best, floor)]
    assert base["more_open"] == ["-10", "0"] and strict["more_open"] == expected_open == ["-10"], (base["more_open"], strict["more_open"])
    assert strict["cannot_separate"] == ["0", "5"], strict["cannot_separate"]


def test_ambient_share_is_half_for_a_picture_at_half_the_light():
    assert abs(std.ambient_share(dim(TEXTURE, 0.5), TEXTURE) - 0.5) <= 0.03


def test_ambient_share_is_zero_for_a_black_dark_picture_and_one_for_equal_or_black_lit():
    black = Image.new("RGB", TEXTURE.size, (0, 0, 0))
    assert std.ambient_share(black, TEXTURE) == 0.0
    assert std.ambient_share(TEXTURE, TEXTURE) == 1.0
    assert std.ambient_share(TEXTURE, black) == 1.0


def test_ambient_share_with_quads_follows_only_the_pixels_inside_them():
    arr = np.asarray(TEXTURE).copy()
    arr[:, :60] = np.asarray(dim(TEXTURE, 0.5))[:, :60]
    dark = Image.fromarray(arr)
    quad = [(0, 0), (60, 0), (60, 80), (0, 80)]
    assert abs(std.ambient_share(dark, TEXTURE, {"left": quad}) - 0.5) <= 0.03
    assert abs(std.ambient_share(dark, TEXTURE) - 0.5) > 0.1


def test_ambient_share_refuses_pictures_of_two_sizes_and_leaves_clipped_pixels_out():
    assert "not the same size" in raises(ValueError, std.ambient_share, TEXTURE, TEXTURE.crop((0, 0, 100, 80)))
    sub = TEXTURE.crop((0, 20, 120, 80))
    base = std.ambient_share(dim(sub, 0.5), sub)
    lit = np.asarray(TEXTURE).copy()
    dark = np.asarray(dim(TEXTURE, 0.5)).copy()
    lit[:20] = 255
    dark[:20] = 255
    assert abs(std.ambient_share(Image.fromarray(dark), Image.fromarray(lit)) - base) < 1e-9


def test_consensus_keeps_only_the_open_tiles_that_every_burst_agrees_on():
    bursts = [result(["-5", "0"], {"-5": (0.05, 0.004), "0": (0.10, 0.01), "5": (0.02, 0.002)}),
              result(["-5"], {"-5": (0.06, 0.005), "0": (0.20, 0.03), "5": (0.02, 0.002)}),
              result(["-5", "0"], {"-5": (0.07, 0.003), "0": (0.30, 0.02), "5": (0.02, 0.002)})]
    out = T.consensus(bursts)
    assert out["more_open"] == ["-5"], out["more_open"]
    assert out["repeats"] == {"photos": 3, "flipped": ["0"]}, out["repeats"]
    assert "0" in out["cannot_separate"] and "5" in out["cannot_separate"], out["cannot_separate"]
    assert out["warnings"] == ["tile 0 read open in some bursts and closed in others, so the photo does not call it open"], out["warnings"]
    assert [c for c in out["checks"] if c["check"] == "repeats"] == [
        {"check": "repeats", "ok": False, "detail": "3 bursts, 1 tile changed between them"}]
    assert out["tiles"]["0"]["score"] == 0.2 and out["tiles"]["0"]["noise"] == 0.03 and out["tiles"]["0"]["spread"] == 0.2, out["tiles"]["0"]
    assert out["tiles"]["-5"]["score"] == 0.06 and out["tiles"]["-5"]["spread"] == 0.02, out["tiles"]["-5"]
    assert raises(ValueError, T.consensus, []) == "no result to combine"


def test_consensus_gives_a_refused_burst_first_and_the_narrow_one_when_grades_differ():
    ok = result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)})
    refused = result([], {}, grade="refused", leads=None, checks=[{"check": "tiles", "ok": False, "detail": "0 of 2 tiles"}])
    out = T.consensus([ok, refused, ok])
    assert out["grade"] == "refused" and out["repeats"] == {"photos": 3, "flipped": []}, out
    assert out["checks"] == refused["checks"], out["checks"]
    narrow = result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)}, grade="narrow", warnings=["narrow warning"])
    out = T.consensus([ok, narrow, ok])
    assert out["grade"] == "narrow" and out["repeats"] == {"photos": 3, "flipped": []}, out
    assert out["warnings"] == ["narrow warning", "the bursts did not grade alike, so the grade and the scores are the weakest one's"], out["warnings"]


def test_bursts_that_grade_unlike_still_call_open_only_what_every_burst_agrees_on():
    full = result(["-5"], {"-5": (0.30, 0.02), "0": (0.10, 0.01), "5": (0.02, 0.002)}, leads="5")
    narrow = result(["-5", "0"], {"-5": (0.05, 0.004), "0": (0.04, 0.003), "5": (0.01, 0.002)}, grade="narrow", leads=None)
    other = result(["-5", "5"], {"-5": (0.31, 0.02), "0": (0.11, 0.01), "5": (0.03, 0.002)}, leads="5")
    out = T.consensus([full, narrow, other])
    assert out["grade"] == "narrow" and out["leads"] is None, out
    assert out["more_open"] == ["-5"] and out["repeats"] == {"photos": 3, "flipped": ["0", "5"]}, out
    assert out["cannot_separate"] == ["0", "5"], out["cannot_separate"]
    assert {k: v["score"] for k, v in out["tiles"].items()} == {"-5": 0.05, "0": 0.04, "5": 0.01}, out["tiles"]
    assert out["checks"][-1] == {"check": "repeats", "ok": False,
                                 "detail": "3 bursts, 2 tiles changed between them, not graded alike"}, out["checks"]
    alike = T.consensus([full, narrow | {"more_open": ["-5"]}])
    assert alike["repeats"]["flipped"] == [] and alike["checks"][-1]["ok"] is False, alike["checks"]


def test_a_verdict_only_one_burst_reached_is_not_said_for_all_of_them():
    tiles = {"-5": (0.30, 0.02), "0": (0.20, 0.01), "5": (0.15, 0.01)}
    up = result(["-5"], tiles, leads=None, none_closed=True, trend=-0.9, test_next="higher",
                warnings=["no tile is closed: test higher than 5", "shared"])
    down = result(["-5"], tiles, leads=None, none_closed=True, trend=0.9, test_next="lower",
                  warnings=["no tile is closed: test lower than -5", "shared"])
    leading = result(["-5"], tiles, leads="5", warnings=["5 is the highest flow in this photo, so a higher one was not tested", "shared"])
    narrow = result(["-5"], tiles, grade="narrow", leads=None, warnings=["shared"])
    for bursts in ([up, leading], [up, narrow]):
        out = T.consensus(bursts)
        assert out["none_closed"] is False and out["leads"] is None, out
        assert not [w for w in out["warnings"] if "no tile is closed" in w or "highest flow" in w], out["warnings"]
        assert out["warnings"].count("shared") == 1, out["warnings"]
    assert T.consensus([up, up])["warnings"] == ["shared", "no tile is closed: test higher than 5"]
    split = T.consensus([up, down])
    assert split["none_closed"] is True and split["test_next"] is None, split
    assert split["warnings"] == ["shared", "no tile is closed in any burst, so the right flow is outside this range, and the "
                                           "bursts do not agree on which way to test"], split["warnings"]
    assert T.consensus([leading, leading])["warnings"] == ["shared", leading["warnings"][0]]


def test_the_two_verdict_warnings_are_the_ones_analyse_writes():
    img, boxes = plate({"-5": face(0.5), "0": face(0.4, seed=1), "5": face(0.3, seed=2)})
    assert any(w.startswith(T.NO_TILE_CLOSED) for w in T.analyse(img, boxes, 0.4)[0]["warnings"])
    img, boxes = plate({"-5": face(0.5), "0": face(0.4, seed=1), "5": face(0.0, seed=2)})
    top = T.analyse(img, boxes, 0.4)[0]
    assert top["leads"] == "5" and any(T.HIGHEST_FLOW in w for w in top["warnings"]), top["warnings"]


def test_one_burst_comes_back_unchanged_except_for_the_repeats_stamp():
    one = result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)}, warnings=["w"])
    out = T.consensus([one])
    assert out == one | {"repeats": {"photos": 1, "flipped": []}}, out
    assert not [c for c in out["checks"] if c["check"] == "repeats"]


def test_consensus_keeps_leads_and_none_closed_only_when_every_burst_agrees():
    tiles = {"-5": (0.05, 0.004), "5": (0.02, 0.002)}
    same = T.consensus([result(["-5"], tiles, leads="5"), result(["-5"], tiles, leads="5")])
    assert same["leads"] == "5", same["leads"]
    split = T.consensus([result(["-5"], tiles, leads="5"), result(["-5"], tiles, leads="-5")])
    assert split["leads"] is None, split["leads"]
    open_all = dict(none_closed=True, trend=-0.9, test_next="higher")
    kept = T.consensus([result(["-5"], tiles, **open_all), result(["-5"], tiles, **open_all)])
    assert (kept["none_closed"], kept["trend"], kept["test_next"]) == (True, -0.9, "higher"), kept
    lost = T.consensus([result(["-5"], tiles, **open_all), result(["-5"], tiles, leads=None)])
    assert lost["none_closed"] is False and lost["trend"] is None and lost["test_next"] is None, lost


def test_consensus_never_changes_the_results_it_is_given():
    bursts = [result(["-5", "0"], {"-5": (0.05, 0.004), "0": (0.10, 0.01), "5": (0.02, 0.002)}, warnings=["w"]),
              result(["-5"], {"-5": (0.06, 0.005), "0": (0.20, 0.03), "5": (0.02, 0.002)}, warnings=["w"])]
    before = copy.deepcopy(bursts)
    T.consensus(bursts)
    T.consensus(bursts[:1])
    assert bursts == before


def test_a_caller_can_add_to_what_consensus_returns_without_changing_what_it_gave():
    for bursts in ([result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)}, warnings=["w"])],
                   [result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)}, warnings=["w"]),
                    result(["-5"], {"-5": (0.06, 0.005), "5": (0.02, 0.002)}, warnings=["w"])],
                   [result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)}, grade="refused"),
                    result(["-5"], {"-5": (0.06, 0.005), "5": (0.02, 0.002)}, grade="refused")],
                   [result(["-5"], {"-5": (0.05, 0.004), "5": (0.02, 0.002)}, grade="full"),
                    result(["-5"], {"-5": (0.06, 0.005), "5": (0.02, 0.002)}, grade="narrow")]):
        before = copy.deepcopy(bursts)
        out = T.consensus(bursts)
        out["warnings"].append("added by the caller")
        out["checks"].append({"check": "added", "ok": True, "detail": ""})
        out["tiles"]["-5"]["score"] = 9.0
        out["left_out"]["5"] = "added"
        assert bursts == before, len(bursts)


def test_ambient_share_is_one_when_no_pixel_can_be_used():
    white = Image.new("RGB", TEXTURE.size, (255, 255, 255))
    assert std.ambient_share(TEXTURE, white) == 1.0, "lit picture clipped everywhere"
    assert std.ambient_share(white, TEXTURE) == 1.0, "dark picture clipped everywhere"
    off_picture = [[(200, 200), (210, 200), (210, 210), (200, 210)]]
    assert std.ambient_share(dim(TEXTURE, 0.5), TEXTURE, off_picture) == 1.0, "quad covers no pixel"


def test_ambient_share_is_one_when_the_dark_picture_is_brighter():
    lit = Image.new("RGB", (40, 40), (100, 100, 100))
    dark = Image.new("RGB", (40, 40), (130, 130, 130))
    assert std.ambient_share(dark, lit) == 1.0


def test_consensus_takes_the_median_trend_and_only_a_test_next_all_bursts_share():
    tiles = {"-5": (0.05, 0.004), "5": (0.02, 0.002)}
    closed = dict(none_closed=True)
    same = T.consensus([result(["-5"], tiles, trend=t, test_next="higher", **closed) for t in (-0.9, -0.7, -0.8234)])
    assert (same["trend"], same["test_next"], same["none_closed"]) == (-0.82, "higher", True), same
    split = T.consensus([result(["-5"], tiles, trend=-0.9, test_next="higher", **closed),
                         result(["-5"], tiles, trend=-0.9, test_next="lower", **closed)])
    assert split["test_next"] is None and split["trend"] == -0.9, split
    unknown = T.consensus([result(["-5"], tiles, trend=-0.9, test_next="higher", **closed),
                           result(["-5"], tiles, trend=None, test_next="higher", **closed)])
    assert unknown["trend"] is None and unknown["test_next"] == "higher", unknown
    partial = T.consensus([result(["-5"], tiles, trend=-0.9, test_next="higher", none_closed=True),
                           result(["-5"], tiles, trend=-0.9, test_next="higher", none_closed=False)])
    assert (partial["none_closed"], partial["trend"], partial["test_next"]) == (False, None, None), partial


def test_consensus_keeps_one_left_out_reason_per_tile_and_the_first_one_seen():
    tiles = {"-5": (0.05, 0.004), "5": (0.02, 0.002)}
    first = result(["-5"], tiles, left_out={"0": "glare: 40% of it is blown out", "5": "too dark to show a seam"})
    second = result(["-5"], tiles, left_out={"-10": "too small: 0.5 pixels per printed line", "0": "too dark to show a seam"})
    out = T.consensus([first, second])
    assert out["left_out"] == {"0": "glare: 40% of it is blown out", "5": "too dark to show a seam",
                               "-10": "too small: 0.5 pixels per printed line"}, out["left_out"]
    assert list(out["left_out"]) == ["0", "5", "-10"], list(out["left_out"])


def test_consensus_says_once_a_warning_several_bursts_share():
    tiles = {"-5": (0.05, 0.004), "5": (0.02, 0.002)}
    shared = ["w", "x"]
    out = T.consensus([result(["-5"], tiles, warnings=shared + ["y"]), result(["-5"], tiles, warnings=shared)])
    assert out["warnings"] == ["w", "x", "y"], out["warnings"]


def test_consensus_says_the_photo_cannot_tell_when_no_tile_is_open_in_every_burst():
    tiles = {"-5": (0.05, 0.004), "5": (0.02, 0.002)}
    cannot = "this photo cannot tell these tiles apart: only a fingertip can pick"
    flipped = "tile 0, 5 read open in some bursts and closed in others, so the photo does not call them open"
    out = T.consensus([result(["0"], tiles), result(["5"], tiles)])
    assert out["more_open"] == [] and out["warnings"] == [cannot, flipped], out["warnings"]
    already = T.consensus([result([], tiles, warnings=[cannot]), result([], tiles, warnings=[cannot])])
    assert already["warnings"] == [cannot], already["warnings"]
    held = T.consensus([result(["-5"], tiles), result(["-5"], tiles)])
    assert cannot not in held["warnings"], held["warnings"]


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
