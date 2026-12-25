"""The photo standard, the tile scores, the tower sums, their tools and their pages.

Tiles are drawn here with known seams, so the right answer is known. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_flow_photos.py
"""

import base64
import io
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image, ImageFilter  # noqa: E402

import api_server  # noqa: E402
import public_url  # noqa: E402
from photo import report, source, standard as std, tiles as T, tower  # noqa: E402
from tools import calibration_photos as tool  # noqa: E402
import tools.camera as cam  # noqa: E402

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


DARK = {"-5": face(0.40), "0": face(0.22, seed=1), "5": face(0.0, seed=2), "10": face(0.15, seed=3)}


class _dirs:
    """Uploads and generated files in a scratch folder."""

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.saved = api_server._UPLOADS, public_url.GENERATED_DIR, public_url.generated_url
        (root / "up").mkdir()
        (root / "gen").mkdir()
        api_server._UPLOADS, public_url.GENERATED_DIR = str(root / "up"), root / "gen"
        public_url.generated_url = lambda p: f"http://x/{Path(p).name}"
        self.up = root / "up"
        return self

    def __exit__(self, *exc):
        api_server._UPLOADS, public_url.GENERATED_DIR, public_url.generated_url = self.saved
        self.tmp.cleanup()


def test_a_good_dark_photo_grades_full_and_names_the_closed_tile():
    img, boxes = plate(DARK)
    r, _, _ = T.analyse(img, boxes, 0.4)
    assert (r["grade"], r["measure"], r["leads"], r["cannot_separate"]) == ("full", "dark share", "5", ["5"]), r
    assert r["more_open"] == ["-5", "0", "10"], r


def test_when_every_tile_is_open_no_tile_leads_and_the_page_says_the_range_is_wrong():
    img, boxes = plate({k: face(v, seed=i) for i, (k, v) in enumerate({"-5": 0.45, "0": 0.3, "5": 0.4}.items())})
    r, seen, quads = T.analyse(img, boxes, 0.4)
    low = min(r["tiles"], key=lambda k: r["tiles"][k]["score"])
    assert r["grade"] == "full" and r["tiles"][low]["score"] > std.CLOSED_DARK, r
    assert r["none_closed"] is True and r["leads"] is None, r
    assert any("no tile is closed" in w and "outside this range" in w for w in r["warnings"]), r["warnings"]
    assert "No tile is closed" in report.tiles_page(img, r, seen, quads)
    with _dirs() as d:
        img.save(d.up / "open.png")
        r = tool.judge_flow_tiles("open.png", boxes, 0.4, old_ratio=1.0)
        assert r["pick"] is None and r["new_ratio"] is None and r["none_closed"] is True, r
    img, boxes = plate(DARK)
    assert T.analyse(img, boxes, 0.4)[0]["none_closed"] is False


def test_an_all_open_plate_says_which_way_only_on_a_steady_trend():
    falling = {str(k): face(v, seed=i) for i, (k, v) in enumerate(zip((-10, -5, 0, 5, 10), (0.45, 0.40, 0.35, 0.30, 0.25)))}
    r = T.analyse(*plate(falling), 0.4)[0]
    assert (r["none_closed"], r["test_next"], r["leads"]) == (True, "higher", None) and r["trend"] <= -std.TREND, r
    assert any("test higher than 10" in w for w in r["warnings"]), r["warnings"]
    rising = {k: falling[str(-int(k))] for k in falling}
    assert T.analyse(*plate(rising), 0.4)[0]["test_next"] == "lower"
    mixed = {str(k): face(v, seed=i) for i, (k, v) in enumerate(zip((-10, -5, 0, 5, 10), (0.42, 0.3, 0.45, 0.28, 0.4)))}
    r = T.analyse(*plate(mixed), 0.4)[0]
    assert r["none_closed"] is True and r["test_next"] is None and any("does not show which way" in w for w in r["warnings"]), r
    few = {k: falling[k] for k in ("-10", "0", "10")}
    assert T.analyse(*plate(few), 0.4)[0]["test_next"] is None
    assert T.trend({"0": {"dark": 0.3}, "5": {"dark": 0.2}}, "dark") == (None, None)


def test_a_tie_names_no_winner_and_no_ratio():
    img, boxes = plate({"-5": face(0.05), "5": face(0.05), "0": face(0.45, seed=1)})
    r, seen, quads = T.analyse(img, boxes, 0.4)
    assert r["grade"] == "full" and r["cannot_separate"] == ["-5", "5"] and r["leads"] is None, r
    assert "between \u22125 and +5" in report.tiles_page(img, r, seen, quads)
    with _dirs() as d:
        img.save(d.up / "a.png")
        r = tool.judge_flow_tiles("a.png", boxes, 0.4, old_ratio=0.98)
        assert r["pick"] is None and r["new_ratio"] is None, r


def test_the_page_names_a_tile_the_photo_could_not_score():
    img, boxes = plate(DARK | {"0": np.full_like(DARK["0"], 255)})
    r, seen, quads = T.analyse(img, boxes, 0.4)
    assert r["leads"] == "5" and any("tile 0 could not be scored" in w for w in r["warnings"]), r["warnings"]
    assert "could not score 0." in report.tiles_page(img, r, seen, quads)


def test_size_is_judged_in_pixels_per_printed_line_not_by_device():
    img, boxes = plate(DARK)
    half = 0.3
    small = img.resize((round(img.width * half), round(img.height * half)), Image.LANCZOS)
    r, _, _ = T.analyse(small, {k: [v * half for v in b] for k, b in boxes.items()}, 0.4)
    assert r["grade"] == "narrow" and not r["checks"][0]["ok"] and r["leads"] is None, r["checks"]
    # the same picture is large enough when each printed line is wider
    assert T.analyse(small, {k: [v * half for v in b] for k, b in boxes.items()}, 0.8)[0]["checks"][0]["ok"]
    tiny = img.resize((round(img.width * 0.08), round(img.height * 0.08)), Image.LANCZOS)
    r, _, _ = T.analyse(tiny, {k: [v * 0.08 for v in b] for k, b in boxes.items()}, 0.4)
    assert r["grade"] == "refused" and "too small" in r["left_out"]["5"], r


def test_a_blurred_photo_loses_its_winner():
    img, boxes = plate(DARK)
    r, _, _ = T.analyse(img.filter(ImageFilter.GaussianBlur(9 * 0.7)), boxes, 0.4)
    assert r["grade"] == "narrow" and r["leads"] is None, r["checks"]


def test_light_filament_only_narrows_the_choice():
    img, boxes = plate({"-10": face(0.4, light=0.7, seam=0.75), "0": face(0.0, light=0.7, seed=1), "5": face(0.02, light=0.7, seam=0.98, seed=2)})
    r, _, _ = T.analyse(img, boxes, 0.4)
    assert (r["grade"], r["measure"], r["leads"]) == ("narrow", "roughness", None), r
    assert r["more_open"] == ["-10"] and r["cannot_separate"] == ["0", "5"], r


def test_a_smooth_tile_does_not_make_camera_noise_look_open():
    seen = {k: {"rough": v, "dark": 0.0, "noise": {"rough": 0, "dark": 0}, "line_px": 1.2, "clipped": 0, "median": 0.7, "sharp": 0, "tilt": 1}
            for k, v in {"-15": 0.0265, "0": 0.0035, "20": 0.0008}.items()}
    img, boxes = plate({k: face(0.0) for k in seen})
    keep, queue = std.measure, list(seen.values())
    std.measure = lambda *a: queue.pop(0) | {"patch": np.ones((4, 4))}
    try:
        r, _, _ = T.analyse(img, boxes, 0.4)
    finally:
        std.measure = keep
    assert r["cannot_separate"] == ["0", "20"] and r["more_open"] == ["-15"], r


def test_a_blown_out_or_black_tile_sits_out_and_two_tiles_are_needed():
    glare = DARK["0"].copy()
    glare[:, : glare.shape[1] // 2] = 255
    img, boxes = plate(DARK | {"0": glare, "10": np.zeros_like(glare)})
    r, _, _ = T.analyse(img, boxes, 0.4)
    assert "glare" in r["left_out"]["0"] and "too dark" in r["left_out"]["10"] and r["leads"] == "5", r["left_out"]
    img, boxes = plate({"0": glare, "5": DARK["5"]})
    r, _, _ = T.analyse(img, boxes, 0.4)
    assert r["grade"] == "refused" and r["leads"] is None and r["cannot_separate"] == [], r


def test_a_turned_tile_scores_the_same_from_its_four_corners():
    img, boxes = plate(DARK)
    turned = img.rotate(90, expand=True)
    quads = {k: [[y0, img.width - x1], [y0, img.width - x0], [y1, img.width - x0], [y1, img.width - x1]] for k, (x0, y0, x1, y1) in boxes.items()}
    flat, side = (T.analyse(i, b, 0.4)[0] for i, b in ((img, boxes), (turned, quads)))
    assert flat["leads"] == side["leads"] == "5"
    assert flat["tiles"]["5"]["line_px"] == side["tiles"]["5"]["line_px"] == 9.0
    assert all(c["ok"] for r in (flat, side) for c in r["checks"] if c["check"] == "tilt")
    assert abs(flat["tiles"]["-5"]["score"] - side["tiles"]["-5"]["score"]) < 0.01


def test_bad_labels_and_boxes_are_refused_with_the_reason():
    img, boxes = plate(DARK)
    for bad, want in (({"0": boxes["0"]}, "two or more"), (boxes | {"x": boxes["0"]}, "digit"), (boxes | {"+5": boxes["0"]}, "same label"),
                      (boxes | {"80": boxes["0"]}, "percent"), (boxes | {"0": [0, 0, 99999, 9]}, "not inside"), (boxes | {"0": [1, 2, 3]}, "give [left"),
                      (boxes | {"0": [[20, 20], [200, 200], [200, 20], [20, 200]]}, "in order"), (boxes | {"0": [50, 50, 50, 90]}, "in order")):
        try:
            T.analyse(img, bad, 0.4)
        except ValueError as exc:
            assert want in str(exc), (want, str(exc))
        else:
            raise AssertionError(f"accepted {bad}")


def test_the_new_ratio_is_the_digit_in_percent():
    assert T.new_ratio(0.98, "5") == 1.029 and T.new_ratio(1.029, "0") == 1.029 and T.new_ratio(1.0, "-7") == 0.93


def test_the_tool_takes_an_upload_and_touch_outranks_the_photo():
    img, boxes = plate(DARK)
    with _dirs() as d:
        img.save(d.up / "any phone.jpg", quality=95)
        r = tool.judge_flow_tiles("any phone.jpg", boxes, 0.4, old_ratio=0.98)
        assert (r["pick"], r["provisional"], r["new_ratio"]) == ("5", True, 1.029), r
        page = Path(r["report_path"])
        assert public_url.generated_file(page.name) == page and "Provisional" in page.read_text()
        r = tool.judge_flow_tiles("any phone.jpg", boxes, 0.4, touch_pick="+10", old_ratio=1.0, filament="<b>x")
        assert (r["pick"], r["provisional"], r["new_ratio"], r["leads"]) == ("10", False, 1.1, "5"), r
        text = Path(r["report_path"]).read_text()
        assert "disagree" in text and "&lt;b&gt;x" in text and "<b>x" not in text


def test_the_tool_refuses_paths_missing_files_and_wrong_picks():
    img, boxes = plate(DARK)
    with _dirs() as d:
        img.save(d.up / "a.png")
        (d.up / "b.png").write_text("not a picture")
        for args, want in ((("/etc/hosts", boxes), "no file named"), (("../gen/a.png", {}), "two or more"), (("b.png", boxes), "not a picture"),
                           (("a.png", boxes, 5.0), "nozzle_mm"), (("a.png", boxes, 0.4, "-9"), "touch_pick"), (("a.png", boxes, 0.4, "5", 9.0), "old_ratio")):
            assert want in tool.judge_flow_tiles(*args)["error"], (want, args[0])
        assert not list(public_url.GENERATED_DIR.iterdir()), "a refused call left a page behind"


def test_an_upload_is_turned_upright_by_its_own_tag():
    img, _ = plate(DARK)
    with _dirs() as d:
        exif = Image.Exif()
        exif[0x0112] = 6
        img.save(d.up / "r.jpg", exif=exif)
        assert source.load("r.jpg").size == (img.height, img.width)


def test_a_burst_drops_the_first_frame_and_every_frame_that_moved():
    greys = [250, 10, 100, 104, 102]
    calls = []

    def snap(name, resolution, quality):
        calls.append((name, resolution, quality))
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (greys[len(calls) - 1],) * 3).save(buf, "PNG")
        return {"data_uri": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}

    keep, cam.get_snapshot = cam.get_snapshot, snap
    try:
        with _dirs():
            r = tool.capture_photo("My Printer/1", 4, 1)
            assert (r["frames_taken"], r["frames_averaged"]) == (4, 3), r
            assert set(calls) == {("My Printer/1", "native", 85)}
            assert source.load(r["photo"]).getpixel((5, 5)) == (102, 102, 102)
            assert r["chamber_light_on"] is None and "warning" not in r, r  # no session: unknown, no claim
            sm, keep_get = tool.session_manager, tool.session_manager.get_printer
            try:
                for state, said in ((False, True), (True, False)):
                    calls.clear()
                    sm.get_printer = lambda n, state=state: types.SimpleNamespace(light_state=state)
                    r = tool.capture_photo("My Printer/1", 4, 1)
                    assert r["chamber_light_on"] is state and ("warning" in r) is said, r
                assert "set_chamber_light" in tool.LIGHT_OFF and "go-ahead" in tool.LIGHT_OFF

                calls.clear()
                sm.get_printer = lambda n: types.SimpleNamespace(light_state=False, _light_state="")
                r = tool.capture_photo("My Printer/1", 4, 1)
                assert r["chamber_light_on"] is None and "warning" not in r, r  # no light report yet: unknown

                def boom(n):
                    raise RuntimeError("no state")
                calls.clear()
                sm.get_printer = boom
                assert tool.capture_photo("My Printer/1", 4, 1)["chamber_light_on"] is None
            finally:
                sm.get_printer = keep_get
            cam.get_snapshot = lambda *a, **k: {"error": "not_connected"}
            assert tool.capture_photo("P") == {"error": "not_connected"}
            for bad in (0, 17, True, 2.5):
                assert "frames" in tool.capture_photo("P", bad)["error"], bad
    finally:
        cam.get_snapshot = keep


def gcode(layers=20):
    out = ["; filament_diameter = 1.75"]
    for n in range(1, layers + 1):
        out += [f"; Z_HEIGHT: {n * 0.48:.2f}", f"G1 F{6000 + 60 * n}", "G1 X0 Y0", *[f"G1 X{10 * k} Y0 E2.00000" for k in range(1, 6)]]
    return "\n".join([*out, "; Z_HEIGHT: 9.60", "G1 X0 Y0"]) + "\n"


def test_tower_flow_comes_from_the_files_own_moves():
    table = tower.gcode_flow(gcode())
    assert len(table) == 20 and table[9][:2] == (10, 4.8)
    assert abs(table[9][2] - 0.2 * 2.405282 * 110) < 1e-3
    try:
        tower.gcode_flow("G1 X1 Y1 E1\n")
    except ValueError:
        pass
    else:
        raise AssertionError("no layers was accepted")


def test_the_typed_range_gives_the_slicers_own_tower():
    table = tower.nominal_flow(55, 86, 1, 0.6)
    assert len(table) == 66 and abs(table[49][2] - 79) < 1e-9 and table[0][1] == 0.48


def test_a_file_that_is_not_the_one_described_is_called_out():
    keep, table = tower.gcode_flow, []
    tower.gcode_flow = lambda text: table
    try:
        with _dirs() as d:
            (d.up / "t.gcode").write_text("x")
            for start, end, step in ((10, 40, 1), (5, 20, 0.5), (5, 30, 1), (40, 70, 1)):
                table = [(n, z, flow * 1.05) for n, z, flow in tower.nominal_flow(start, end, step, 0.6)]
                assert tool.judge_flow_tower([], start, end, step, 0.6, gcode_file="t.gcode")["warnings"] == [], start
            r = tool.judge_flow_tower([], 70, 100, 1, 0.6, gcode_file="t.gcode")
            assert "Check that this is the file" in r["warnings"][0] and "Check that this is the file" in Path(r["report_path"]).read_text()
            assert tool.judge_flow_tower([], gcode_file="t.gcode")["warnings"] == []
    finally:
        tower.gcode_flow = keep


def test_a_runaway_tower_is_refused_before_it_is_built():
    for start, end, step in ((5, 30, 1e-4), (5, 30, 1e-9), (5, 1e12, 1), (5, float("inf"), 1), (float("nan"), 30, 1)):
        assert "error" in tool.judge_flow_tower([], start, end, step), (start, end, step)


def test_only_the_names_this_server_makes_are_served():
    with _dirs():
        for name, ok in (("photo_H2D_20261222-010203_0a1b2c.png", True), ("flow_report_tiles_20261222-010203_0a1b2c.html", True),
                         ("flow_report_ranked_20261222-010203_0a1b2c.html", True), ("photo_passport.png", False), ("flow_report_x.html", False), ("photo_H2D_20261222-010203_0a1b2c.html", False)):
            (public_url.GENERATED_DIR / name).write_text("x")
            assert (public_url.generated_file(name) is not None) == ok, name


def test_the_limit_is_the_lowest_trusted_break_less_the_margin():
    table = tower.nominal_flow(55, 86, 1, 0.6)
    r = tower.decide(table, [{"layer": 49, "confidence": "high"}, {"layer": 52}, {"layer": 20, "confidence": "low"}])
    assert r["limit"] == int((55 + 49 * 0.48) * 0.9) and not r["provisional"], r
    r = tower.decide(table, [{"layer": 20, "confidence": "low"}])
    assert r["limit"] == int((55 + 20 * 0.48) * 0.9) and r["provisional"], r
    assert tower.decide(table, [])["limit"] is None


def test_the_models_own_marks_check_the_layer_count():
    table = tower.nominal_flow(55, 86, 1, 0.6)
    top = table[-1][1]
    rows = [2000 - 1000 * z / top for z in (2, 4, 6)]
    assert tower.mark_check({"base_y": 2000, "rim_y": 1000, "marks_y": rows}, table)["ok"]
    bad = tower.mark_check({"base_y": 2000, "rim_y": 1000, "marks_y": [r + 1000 * 0.9 / top for r in rows]}, table)
    assert not bad["ok"] and bad["worst_layers"] > 1.5, bad
    assert tower.mark_check({"base_y": 2000, "rim_y": 1000}, table) is None


def test_the_tower_tool_writes_a_page_and_names_a_bad_input():
    with _dirs() as d:
        Image.new("RGB", (800, 600), "grey").save(d.up / "t.png")
        (d.up / "t.gcode").write_text(gcode(30))
        rows = {"base_y": 550, "rim_y": 50, "marks_y": [480]}
        r = tool.judge_flow_tower([{"layer": 25, "face": "<i>mid"}], gcode_file="t.gcode", photo="t.png", photo_rows=rows)
        text = Path(r["report_path"]).read_text()
        assert r["limit"] == int(r["breaks"][0]["flow"] * 0.9) and "&lt;i&gt;mid" in text and "measured" in r["flow_source"], r
        clean = tool.judge_flow_tower([], 55, 86, 1, 0.6)
        assert clean["limit"] is None and "never broke" in Path(clean["report_path"]).read_text()
        for kw, want in (({"breaks": [{"layer": 99}]}, "outside"), ({"breaks": ["x"]}, "each break"), ({"breaks": [], "margin": 100}, "margin"),
                         ({"breaks": [], "start": 9, "end": 5}, "start below end"), ({"breaks": [], "photo_rows": {"base_y": 1}}, "photo_rows"),
                         ({"breaks": [{"layer": 5, "confidence": "sure"}]}, "confidence"), ({"breaks": [], "gcode_file": "none"}, "no file")):
            args = {"start": 55, "end": 86, "step": 1, "nozzle_mm": 0.6} | kw
            assert want in tool.judge_flow_tower(**args)["error"], (want, tool.judge_flow_tower(**args))


def test_no_photo_code_names_a_phone_or_reaches_for_one():
    for path in (Path(__file__).parent / "photo").glob("*.py"):
        text = path.read_text().lower()
        assert "adb" not in text and "subprocess" not in text, path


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
