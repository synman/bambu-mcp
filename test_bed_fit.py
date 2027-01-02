"""test_bed_fit.py: checks calibration/bed_fit.py on pictures drawn from the lens fit itself."""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from calibration import bed_fit  # noqa: E402
from camera import plate_view  # noqa: E402

MODEL = "Bambu Lab H2D"
PLATE = (350.0, 320.0)
RECT = [(0.0, 0.0), (PLATE[0], 0.0), (PLATE[0], PLATE[1]), (0.0, PLATE[1])]
OUTWARD = {"front": (0.0, -1.0), "right": (1.0, 0.0), "back": (0.0, 1.0), "left": (-1.0, 0.0)}
VIEW = plate_view.view(MODEL)
SS = 4  # supersampling, so the drawn edge sits at its true sub-pixel place
SHIFT = bed_fit._shift_picture
TMP = Path(tempfile.mkdtemp(prefix="bedfit-test-"))
atexit.register(shutil.rmtree, TMP, True)


def _dense(outline, step=2.0):
    """The outline with a point every step mm: the lens bends plate edges, so a chord would be wrong."""
    out = []
    for (ax, ay), (bx, by) in zip(outline, (*outline[1:], outline[0])):
        n = max(2, int(np.hypot(bx - ax, by - ay) / step))
        out += [(ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(n)]
    return out


def _draw(view, height, shapes=None, noise=4.0, seed=1):
    """A picture drawn from the view: shapes of (plate outline, grey) on ground 40, then noise."""
    w, h = view.picture
    big = Image.new("L", (w * SS, h * SS), 40)
    draw = ImageDraw.Draw(big)
    for outline, fill in shapes or [(RECT, 90)]:
        pts = [view.project(x, y, 0.0, height) for x, y in _dense(outline)]
        draw.polygon([(SS * u + SS / 2, SS * v + SS / 2) for u, v in pts], fill=fill)
    img = np.asarray(big.resize((w, h), Image.BOX), dtype=float)
    return img + np.random.default_rng(seed).normal(0.0, noise, img.shape)


def _save(name: str, gray) -> str:
    path = TMP / name
    Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8)).save(path)
    return str(path)


def _moved(dx: float, dy: float = 0.0) -> plate_view.View:
    return dataclasses.replace(VIEW, t=(VIEW.t[0] + dx, VIEW.t[1] + dy, VIEW.t[2]))


def _cli(argv) -> tuple[str, int]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        code = bed_fit.main(argv)
    return buf.getvalue(), code


def _exact_shifts(truth: plate_view.View, height: float) -> dict[str, float]:
    """Each edge's true signed offset in the fit's picture, the median over its points in view, outward positive."""
    out = {}
    for i, name in enumerate(bed_fit.EDGES):
        (ax, ay), (bx, by) = RECT[i], RECT[(i + 1) % 4]
        ox, oy = OUTWARD[name]
        length = float(np.hypot(bx - ax, by - ay))
        ex, ey = (bx - ax) / length * 0.5, (by - ay) / length * 0.5
        expects = []
        for s in np.linspace(0.0, 1.0, 41):
            x, y = ax + (bx - ax) * s, ay + (by - ay) * s
            pix = np.array(VIEW.project(x, y, 0.0, height))
            if not (60 <= pix[0] <= VIEW.picture[0] - 60 and 60 <= pix[1] <= VIEW.picture[1] - 60):
                continue
            along = np.subtract(VIEW.project(x + ex, y + ey, 0.0, height), VIEW.project(x - ex, y - ey, 0.0, height))
            normal = np.array([along[1], -along[0]])
            normal = normal if normal @ (np.array(VIEW.project(x + ox, y + oy, 0.0, height)) - pix) > 0 else -normal
            expects.append(float((np.array(truth.project(x, y, 0.0, height)) - pix) @ normal / np.linalg.norm(normal)))
        out[name] = float(np.median(expects))
    return out


def _hidden_box(points) -> plate_view.View:
    us, vs = [p[0] for p in points], [p[1] for p in points]
    x0, y0, x1, y1 = min(us) - 3, min(vs) - 3, max(us) + 3, max(vs) + 3
    return dataclasses.replace(VIEW, hides=(((x0, y0), (x1, y0), (x1, y1), (x0, y1)),))


def test_drawn_pictures_read_exact():
    for height in (10.0, 35.0, 60.0, 120.0):
        m = bed_fit.edge_miss(_draw(VIEW, height), VIEW, PLATE, height)
        for name in bed_fit.EDGES:
            assert m.edges[name] is not None, (height, name)
            assert abs(m.edges[name].shift_px) < 0.5, (height, name, m.edges[name])
        assert m.miss_px < 0.5 and m.overlap > 0.99, (height, m)


def test_moved_view_reads_the_real_miss_with_its_sign():
    for dx in (3.0, -3.0):  # the real edge lies outside the drawn one, then inside it
        expect_all = _exact_shifts(_moved(dx), 35.0)
        m = bed_fit.edge_miss(_draw(_moved(dx), 35.0), VIEW, PLATE, 35.0)
        for name in bed_fit.EDGES:
            expect, got = expect_all[name], m.edges[name].shift_px
            assert abs(got - expect) < 0.5, (dx, name, got, expect)
            assert abs(expect) < 1.0 or np.sign(got) == np.sign(expect), (dx, name, got, expect)
            assert m.edges[name].miss_px > 0, (dx, name, m.edges[name])


def test_overlap_is_the_shared_over_joined_area_of_the_moved_view():
    height = 35.0
    m = bed_fit.edge_miss(_draw(_moved(3.0), height), VIEW, PLATE, height)
    shifts = _exact_shifts(_moved(3.0), height)
    drawn = np.array([VIEW.project(x, y, 0.0, height) for x, y in RECT], float)
    lines = []
    for i, name in enumerate(bed_fit.EDGES):
        p, q = drawn[i], drawn[(i + 1) % 4]
        n = np.array([-(q - p)[1], (q - p)[0]]) / np.linalg.norm(q - p)
        lines.append((p + shifts[name] * n, q - p))
    moved = np.array([a1 + np.linalg.solve(np.c_[d1, -d2], a2 - a1)[0] * d1
                      for (a1, d1), (a2, d2) in ((lines[k - 1], lines[k]) for k in range(4))])
    gv, gu = np.mgrid[0:VIEW.picture[1], 0:VIEW.picture[0]].astype(float)
    a, b = bed_fit._fill(drawn, gu, gv), bed_fit._fill(moved, gu, gv)
    iou = np.count_nonzero(a & b) / np.count_nonzero(a | b)
    assert abs(m.overlap - iou) < 0.003, (m.overlap, iou)


def test_blank_picture_gives_none_for_miss_and_overlap():
    m = bed_fit.edge_miss(np.full((VIEW.picture[1], VIEW.picture[0]), 40.0), VIEW, PLATE, 35.0)
    assert m.miss_px is None and m.overlap is None, m
    assert all(m.edges[n] is None for n in bed_fit.EDGES), m.edges


def test_glare_moves_its_edge_and_not_the_picture():
    w, d = PLATE
    glare = ([(w + 4.0, 0.0), (w + 8.0, 0.0), (w + 8.0, d), (w + 4.0, d)], 200)
    m = bed_fit.edge_miss(_draw(VIEW, 35.0, shapes=[(RECT, 90), glare]), VIEW, PLATE, 35.0)
    assert abs(m.edges["right"].shift_px) > 2.0, m.edges["right"]
    assert m.miss_px < 0.5, m


def test_step_in_the_last_samples_of_a_line_is_not_used():
    def profile(at: int) -> np.ndarray:
        prof = np.full((1, bed_fit.SIDE.size), 40.0)
        prof[0, :at + 1] = 90.0
        return prof
    assert bed_fit._locate(profile(60))[1][0]
    assert bed_fit._locate(profile(116))[1][0]
    assert not bed_fit._locate(profile(117))[1][0]
    assert not bed_fit._locate(profile(2))[1][0]


def test_a_step_is_placed_between_samples_by_a_parabola():
    x0 = 60.3  # the true edge, in sample positions; the step is 0.3 samples past the drawn edge
    cov = np.clip(x0 - np.arange(bed_fit.SIDE.size) + 0.5, 0.0, 1.0)
    pos, keep = bed_fit._locate((40.0 + 50.0 * cov)[None, :])
    assert keep[0] and 0.3 <= pos[0] < 0.47, pos


def test_edge_out_of_view_is_not_measured_and_the_rest_is():
    height = 35.0
    cs = [VIEW.project(x, y, 0.0, height) for x, y in RECT]
    i = int(np.argmax([min(cs[k][0], cs[(k + 1) % 4][0]) for k in range(4)]))
    cut = int(min(cs[i][0], cs[(i + 1) % 4][0])) - 30
    narrow = dataclasses.replace(VIEW, picture=(cut, VIEW.picture[1]))
    m = bed_fit.edge_miss(_draw(narrow, height), narrow, PLATE, height)
    assert m.edges[bed_fit.EDGES[i]] is None, m.edges
    assert all(m.edges[n] is not None for n in bed_fit.EDGES if n != bed_fit.EDGES[i]), m.edges


def test_edge_under_a_hidden_region_is_not_measured_and_the_rest_is():
    height = 35.0
    front = [VIEW.project(x, 0.0, 0.0, height) for x in np.linspace(0.0, PLATE[0], 50)]
    m = bed_fit.edge_miss(_draw(VIEW, height), _hidden_box(front), PLATE, height)
    assert m.edges["front"] is None, m.edges
    assert all(m.edges[n] is not None for n in ("right", "back", "left")), m.edges


def test_edge_with_fewer_than_fifteen_points_is_not_measured():
    height = 35.0
    tail = [VIEW.project(PLATE[0], y, 0.0, height) for y in np.linspace(PLATE[1] * 0.03, PLATE[1], 60)]
    m = bed_fit.edge_miss(_draw(VIEW, height), _hidden_box(tail), PLATE, height)
    assert m.edges["right"] is None, m.edges
    assert all(m.edges[n] is not None for n in ("front", "back", "left")), m.edges


def test_edge_without_a_step_is_not_measured_and_the_rest_is():
    w, d = PLATE
    flat = [([(0.0, -50.0), (w, -50.0), (w, d), (0.0, d)], 90)]
    m = bed_fit.edge_miss(_draw(VIEW, 35.0, shapes=flat), VIEW, PLATE, 35.0)
    assert m.edges["front"] is None, m.edges
    assert all(m.edges[n] is not None for n in ("right", "back", "left")), m.edges


def test_planted_shift_is_true_on_a_good_picture_and_false_on_noise():
    assert bed_fit.planted_shift_ok(_draw(VIEW, 60.0), VIEW, PLATE, 60.0)
    noise = np.random.default_rng(7).normal(40.0, 4.0, (VIEW.picture[1], VIEW.picture[0]))
    assert not bed_fit.planted_shift_ok(noise, VIEW, PLATE, 60.0)


def _planted_with(shift) -> bool:
    """The planted check with _shift_picture replaced by a faulty one; the real one is restored after."""
    bed_fit._shift_picture = shift
    try:
        return bed_fit.planted_shift_ok(_draw(VIEW, 60.0), VIEW, PLATE, 60.0)
    finally:
        bed_fit._shift_picture = SHIFT


def test_planted_shift_is_false_when_the_move_right_fails_alone():
    assert not _planted_with(lambda g, du, dv: g if du else SHIFT(g, du, dv))


def test_planted_shift_is_false_when_the_move_down_fails_alone():
    assert not _planted_with(lambda g, du, dv: g if dv else SHIFT(g, du, dv))


def test_planted_shift_is_false_when_an_edge_is_lost_after_the_move():
    assert not _planted_with(lambda g, du, dv: np.full_like(g, 40.0) if du else SHIFT(g, du, dv))


def test_planted_shift_is_false_when_it_reads_back_more_than_a_pixel_off():
    assert not _planted_with(lambda g, du, dv: SHIFT(g, 3.0, dv) if du else SHIFT(g, du, dv))


def _start_and_frames(dx_rv: float, dt: float):
    start = dataclasses.replace(VIEW, rv=(VIEW.rv[0] + dx_rv, VIEW.rv[1], VIEW.rv[2]), t=(VIEW.t[0] + dt,) + VIEW.t[1:])
    train = [(_draw(VIEW, h, seed=i), h) for i, h in enumerate((10.0, 35.0, 60.0, 120.0))]
    return start, train


def test_refine_recovers_a_moved_view_on_frames_it_never_saw():
    start, train = _start_and_frames(0.01, 3.0)
    fitted = bed_fit.refine(train, start, PLATE)
    assert fitted != start
    for h in (20.0, 90.0):
        assert bed_fit.edge_miss(_draw(VIEW, h, seed=9), start, PLATE, h).miss_px > 2.0
        m = bed_fit.edge_miss(_draw(VIEW, h, seed=9), fitted, PLATE, h)
        assert m.miss_px < 0.5, (h, m)


def test_refine_keeps_the_old_view_when_the_gain_is_under_the_minimum():
    frames = [(_draw(VIEW, h, seed=i), h) for i, h in enumerate((35.0, 120.0))]
    assert bed_fit.refine(frames, VIEW, PLATE) is VIEW
    noise = [(np.random.default_rng(3).normal(40.0, 4.0, (VIEW.picture[1], VIEW.picture[0])), 35.0)]
    assert bed_fit.refine(noise, VIEW, PLATE) is VIEW


def test_refine_takes_a_gain_of_half_a_pixel_and_not_one_of_a_fifth():
    _, train = _start_and_frames(0.0, 0.0)
    small, large = _moved(0.3), _moved(0.5)  # gains of about 0.22 px and 0.51 px on these frames
    assert bed_fit.refine(train, small, PLATE) is small
    assert bed_fit.refine(train, large, PLATE) is not large


def test_refine_stops_at_its_round_count():
    start, train = _start_and_frames(0.02, 5.0)
    held = _draw(VIEW, 20.0, seed=9)
    saved = bed_fit.MAX_ROUNDS
    bed_fit.MAX_ROUNDS = 1
    try:
        one_round = bed_fit.refine(train, start, PLATE)
    finally:
        bed_fit.MAX_ROUNDS = saved
    assert bed_fit.edge_miss(held, one_round, PLATE, 20.0).miss_px > 0.5
    assert bed_fit.edge_miss(held, bed_fit.refine(train, start, PLATE), PLATE, 20.0).miss_px < 0.5


def test_refine_backs_off_a_refused_step_from_a_focal_length_20_percent_out():
    start = dataclasses.replace(VIEW, f=VIEW.f * 1.2)
    train = [(_draw(VIEW, h, seed=i), h) for i, h in enumerate((10.0, 35.0, 60.0, 120.0))]
    fitted = bed_fit.refine(train, start, PLATE)
    assert fitted is not start
    assert bed_fit.edge_miss(_draw(VIEW, 20.0, seed=9), fitted, PLATE, 20.0).miss_px < 1.3


def test_cli_refuses_with_exit_2_for_unknown_model_same_file_no_height_bad_height_and_a_non_picture():
    f = _save("h35.png", _draw(VIEW, 35.0))
    text = TMP / "text.png"
    text.write_text("not a picture")
    m = ["--model", MODEL]
    assert _cli(["--model", "Nope", "--check", f + "@35"])[1] == 2
    assert _cli(m + ["--fit", f + "@35", "--check", f + "@35"])[1] == 2
    assert _cli(m + ["--check", f])[1] == 2
    assert _cli(m + ["--check", "@35"])[1] == 2
    assert _cli(m + ["--check", f + "@xx"])[1] == 2
    assert _cli(m + ["--check", str(text) + "@35"])[1] == 2
    assert _cli(m + ["--check", _save("wrong.png", np.full((300, 400), 40.0)) + "@35"])[1] == 2


def test_cli_scales_a_picture_of_the_same_shape_and_another_size():
    small = TMP / "small.png"
    Image.open(_save("h35.png", _draw(VIEW, 35.0))).resize((VIEW.picture[0] // 2, VIEW.picture[1] // 2)).save(small)
    out, code = _cli(["--model", MODEL, "--check", str(small) + "@35"])
    assert code == 0 and "before" in out, out


def test_cli_gives_no_numbers_and_exit_1_for_a_picture_whose_planted_shift_fails():
    noise = _save("noise.png", np.random.default_rng(7).normal(40.0, 4.0, (VIEW.picture[1], VIEW.picture[0])))
    blank = _save("blank.png", np.full((VIEW.picture[1], VIEW.picture[0]), 40.0))
    for bad in (noise, blank):
        out, code = _cli(["--model", MODEL, "--check", bad + "@35"])
        assert code == 1 and "no result" in out and "planted" in out, out
        assert "before" not in out and "overlap" not in out, out


def test_cli_table_and_json_hold_the_numbers_measured_on_each_picture():
    f35, f120 = _save("h35.png", _draw(VIEW, 35.0, seed=35)), _save("h120.png", _draw(VIEW, 120.0))
    jp = TMP / "out.json"
    out, code = _cli(["--model", MODEL, "--check", f35 + "@35", f120 + "@120", "--json", str(jp)])
    assert code == 0, out
    data = json.loads(jp.read_text())
    assert data["refined"] is None, data
    for i, (path, h) in enumerate(((f35, 35.0), (f120, 120.0))):
        m = bed_fit.edge_miss(bed_fit._picture(Path(path), VIEW), VIEW, PLATE, h)
        assert bed_fit._row(f"{path} @{h:g} before", m) in out, out
        assert data["checks"][i]["file"] == path and data["checks"][i]["height"] == h, data
        assert data["checks"][i]["before"] == dataclasses.asdict(m), data


def test_cli_fit_table_and_json_hold_the_refined_terms_and_the_numbers_after():
    t35, t60, t120 = (_save(f"t{h}.png", _draw(_moved(3.0), float(h), seed=h)) for h in (35, 60, 120))
    jp = TMP / "fit.json"
    out, code = _cli(["--model", MODEL, "--fit", t35 + "@35", t60 + "@60", "--check", t120 + "@120", "--json", str(jp)])
    assert code == 0, out
    fit = bed_fit.refine([(bed_fit._picture(Path(t35), VIEW), 35.0), (bed_fit._picture(Path(t60), VIEW), 60.0)],
                         VIEW, PLATE)
    terms = bed_fit._terms(fit)
    for key, value in terms.items():
        assert f"  {key} = {value!r}" in out, (key, out)
    data = json.loads(jp.read_text())
    assert data["refined"] == {k: list(v) if isinstance(v, tuple) else v for k, v in terms.items()}, data
    m = bed_fit.edge_miss(bed_fit._picture(Path(t120), VIEW), fit, PLATE, 120.0)
    assert bed_fit._row(f"{t120} @120 after ", m) in out, out
    assert data["checks"][0]["after"] == dataclasses.asdict(m), data
    assert data["checks"][0]["before"]["miss_px"] > data["checks"][0]["after"]["miss_px"], data


def test_cli_says_in_one_sentence_and_no_terms_when_the_fit_does_not_improve():
    f35, f120 = _save("h35.png", _draw(VIEW, 35.0, seed=35)), _save("h120.png", _draw(VIEW, 120.0))
    f35b = _save("h35b.png", _draw(VIEW, 35.0, seed=36))
    out, code = _cli(["--model", MODEL, "--fit", f35 + "@35", f120 + "@120", "--check", f35b + "@35"])
    assert code == 0 and "the fit does not improve on the current lens terms, so they stand" in out, out
    assert "refined lens terms" not in out and " rv = " not in out, out


def test_cli_leaves_out_a_fit_picture_that_fails_and_exits_1_naming_it():
    f35 = _save("h35.png", _draw(VIEW, 35.0, seed=35))
    noise = _save("noise.png", np.random.default_rng(7).normal(40.0, 4.0, (VIEW.picture[1], VIEW.picture[0])))
    out, code = _cli(["--model", MODEL, "--fit", noise + "@35", "--check", f35 + "@35"])
    assert code == 1 and "left out of the fit" in out and "no fit picture" in out, out
    assert "refined lens terms" not in out, out


def test_cli_names_an_edge_not_measured_in_the_table():
    # the front edge has no step: the plate runs on 600 mm past it, so nothing is drawn across it
    ext = _save("ext.png", _draw(VIEW, 35.0, shapes=[([(0, -600), (PLATE[0], -600), (PLATE[0], PLATE[1]),
                                                      (0, PLATE[1])], 90)]))
    out, code = _cli(["--model", MODEL, "--check", ext + "@35"])
    assert code == 0 and "front not measured" in out, out


# ---- the numbers the output and the json carry ----------------------------------------------------------------------

def test_row_prints_each_value_it_was_given_as_it_is_printed():
    edges = {"front": bed_fit.EdgeMiss(40, 0.5, 0.25), "right": None,
             "back": bed_fit.EdgeMiss(40, 1.0, -0.5), "left": bed_fit.EdgeMiss(40, 0.5, 0.75)}
    assert bed_fit._row("L", bed_fit.Miss(35.0, edges, 0.28, 0.99)) == (
        "L  front +0.25  right not measured  back -0.50  left +0.75  picture 0.28 px  overlap 99.00%")


def test_row_says_picture_not_measured_and_does_not_crash():
    none = {n: None for n in bed_fit.EDGES}
    assert bed_fit._row("L", bed_fit.Miss(35.0, none, None, None)).endswith("  picture not measured")


def test_terms_hold_every_lens_term_of_the_view():
    assert bed_fit._terms(VIEW) == {"rv": VIEW.rv, "t": VIEW.t, "f": VIEW.f, "k1": VIEW.k1, "k2": VIEW.k2,
                                    "cx": VIEW.cx, "cy": VIEW.cy}


# ---- the overlap's sign and the refit's refused steps ---------------------------------------------------------------

def _area(poly: np.ndarray) -> float:
    x, y = poly[:, 0], poly[:, 1]
    return 0.5 * abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))


def _clip(subject: np.ndarray, clipper: np.ndarray) -> np.ndarray:
    """Sutherland-Hodgman: the part of convex subject inside convex clipper, either orientation."""
    if _area_sign(clipper) < 0:
        clipper = clipper[::-1]
    out = list(subject)
    for a, b in zip(clipper, np.roll(clipper, -1, axis=0)):
        side = lambda p: (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
        inp, out = out, []
        for cur, nxt in zip(inp, inp[1:] + inp[:1]):
            sc, sn = side(cur), side(nxt)
            if sc >= 0:
                out.append(cur)
            if (sc >= 0) != (sn >= 0):
                t = sc / (sc - sn)
                out.append(cur + t * (nxt - cur))
    return np.array(out) if len(out) >= 3 else np.empty((0, 2))


def _area_sign(poly: np.ndarray) -> float:
    x, y = poly[:, 0], poly[:, 1]
    return float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _jaccard(a: np.ndarray, b: np.ndarray, picture: tuple[int, int]) -> float:
    """Shared over joined area of two convex outlines, counting only what lies in the picture."""
    box = np.array([(0, 0), (picture[0], 0), (picture[0], picture[1]), (0, picture[1])], float)
    a, b = _clip(a, box), _clip(b, box)
    inter = _area(_clip(a, b)) if len(a) and len(b) else 0.0
    return inter / (_area(a) + _area(b) - inter)


def _pushed_quad(quad: np.ndarray, shift: float) -> np.ndarray:
    """The quad with every edge pushed by shift px along its normal, away from the quad's centre when shift > 0."""
    centre = quad.mean(axis=0)
    lines = []
    for i in range(4):
        p, q = quad[i], quad[(i + 1) % 4]
        d = q - p
        n = np.array([-d[1], d[0]]) / np.linalg.norm(d)
        if n @ ((p + q) / 2 - centre) < 0:
            n = -n
        lines.append((p + shift * n, d))
    return np.array([a1 + np.linalg.solve(np.c_[d1, -d2], a2 - a1)[0] * d1
                     for (a1, d1), (a2, d2) in ((lines[k - 1], lines[k]) for k in range(4))])


def test_overlap_of_an_outward_shift_is_drawn_over_grown_and_an_inward_one_is_shrunk_over_drawn():
    height = 35.0
    drawn = np.array([VIEW.project(x, y, 0.0, height) for x, y in RECT], float)
    for s in (20.0, -20.0):
        edges = {n: bed_fit.EdgeMiss(points=40, miss_px=abs(s), shift_px=s) for n in bed_fit.EDGES}
        expect = _jaccard(drawn, _pushed_quad(drawn, s), VIEW.picture)
        got = bed_fit._overlap(VIEW, PLATE, height, edges)
        assert abs(got - expect) < 0.002, (s, got, expect)


def test_refine_never_takes_a_step_that_makes_the_misses_worse():
    start, train = _start_and_frames(0.01, 3.0)
    real = bed_fit._jacobian
    bed_fit._jacobian = lambda p, r, v, data: real(p, r, v, data) * 1e-3  # every step 1000 times too long
    try:
        fitted = bed_fit.refine(train, start, PLATE)
    finally:
        bed_fit._jacobian = real
    assert bed_fit.edge_miss(_draw(VIEW, 20.0, seed=9), fitted, PLATE, 20.0).miss_px < 0.5


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
