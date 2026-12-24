"""The capture and judge wiring: bursts, the light check and repeats. The tile plan has test_flow_camera_plan.py.

The fake camera returns real pictures with a little noise per frame, and the real tools capture, judge and build
from them. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_flow_camera_wiring.py
"""

import base64
import io
import json
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import api_server  # noqa: E402
import public_url  # noqa: E402
from photo import source, standard as std, tiles as T  # noqa: E402
from tools import calibration_photos as tool  # noqa: E402
import tools.camera as cam  # noqa: E402

BED = np.full((1080, 1680, 3), 180, np.float32)  # a plain grey bed, the size of the H2D chamber camera


def face(open_, line_px=6.0, light=0.35, seam=0.05, seed=0):
    """A 40 x 20 mm tile face with 45 degree lines. `open_` is the share of each line pitch that is a dark seam."""
    wide, high = (round(line_px * mm / (0.4 * std.LINE_PER_NOZZLE)) for mm in std.FACE_MM)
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
PLATE_IMG, PLATE_BOXES = plate(DARK)
PLATE = np.asarray(PLATE_IMG, dtype=np.float32)
sm = tool.session_manager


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


class FakePrinter:
    """A printer whose chamber light the test can read and set. Every set is recorded."""

    def __init__(self, on=True):
        self._on = on
        self.sets = []

    @property
    def light_state(self):
        return self._on

    @light_state.setter
    def light_state(self, value):
        self.sets.append(value)
        self._on = value


class StuckPrinter(FakePrinter):
    """A printer whose light cannot be switched."""

    @FakePrinter.light_state.setter
    def light_state(self, value):
        raise RuntimeError("bus busy")


class FakeCamera:
    """Stands in for get_snapshot: a picture with a little noise per frame, multiplied by `dark` while the light is off."""

    def __init__(self, base, printer=None, dark=1.0, seed=0):
        self.base, self.printer, self.dark = base, printer, dark
        self.noise = np.random.default_rng(seed).normal(0, 1.0, base.shape)
        self.calls = 0

    def __call__(self, name, resolution="native", quality=85):
        self.calls += 1
        frame = self.base + np.roll(self.noise, 7 * self.calls, axis=0)[:len(self.base)]  # other noise in every frame
        if self.printer is not None and not self.printer.light_state:
            frame = frame * self.dark
        buf = io.BytesIO()
        Image.fromarray(np.clip(frame, 0, 255).round().astype("uint8")).save(buf, "BMP")  # quick to write
        return {"data_uri": "data:image/bmp;base64," + base64.b64encode(buf.getvalue()).decode()}


class _rig:
    """Puts a fake camera and an optional printer session in place of the real ones, and restores them on exit."""

    def __init__(self, camera, printer=None):
        self.camera, self.printer = camera, printer

    def __enter__(self):
        self.saved = cam.get_snapshot, sm.get_printer, source.SETTLE_S
        cam.get_snapshot = self.camera
        sm.get_printer = lambda name: self.printer
        source.SETTLE_S = 0.0  # the light settle wait: no test waits
        return self

    def __exit__(self, *exc):
        cam.get_snapshot, sm.get_printer, source.SETTLE_S = self.saved


def _row(result, name):
    return next(c for c in result["checks"] if c["check"] == name)


# capture_photo


def test_the_default_capture_takes_three_bursts_of_eight_and_keeps_three_repeats():
    printer = FakePrinter(on=True)
    camera = FakeCamera(PLATE, printer)
    with _dirs(), _rig(camera, printer):
        r = tool.capture_photo("P/1")
        assert "error" not in r, r
        assert camera.calls == 8 * 3 + 1, camera.calls
        assert len(r["repeats"]) == 3, r
        assert r["chamber_light_on"] is True and source.facts(r["photo"])["light_on"] is True, r


def test_bad_bursts_and_an_over_budget_frame_count_are_refused_before_any_snapshot():
    camera = FakeCamera(PLATE)
    with _dirs(), _rig(camera):
        for bursts in (0, 4, True, 1.5):
            assert "bursts is a whole number" in tool.capture_photo("P/1", 8, bursts)["error"], bursts
        assert "frames times bursts is at most" in tool.capture_photo("P/1", 16, 2)["error"]
    assert camera.calls == 0


def test_a_capture_with_the_light_off_warns_and_its_facts_say_so():
    printer = FakePrinter(on=False)
    with _dirs(), _rig(FakeCamera(PLATE, printer), printer):
        r = tool.capture_photo("P/1", 2, 1)
        assert r["chamber_light_on"] is False and r["warning"] == tool.LIGHT_OFF, r
        assert source.facts(r["photo"])["light_on"] is False


def test_ambient_check_without_permission_asks_first_and_touches_nothing():
    printer = FakePrinter(on=True)
    camera = FakeCamera(PLATE, printer)
    with _dirs(), _rig(camera, printer):
        assert tool.capture_photo("P/1", 2, 1, ambient_check=True) == {"error": tool.AMBIENT_GO}
    assert camera.calls == 0 and printer.sets == []


def test_ambient_check_with_a_low_share_is_quiet_and_puts_the_light_back_on():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.2), printer):
        r = tool.capture_photo("P/1", 2, 2, ambient_check=True, user_permission=True)
        assert "error" not in r, r
        assert printer.sets == [False, True] and printer.light_state is True, printer.sets
        assert r["chamber_light_on"] is True and "warning" not in r, r
        expected = std.ambient_share(source.load(r["dark_photo"]), source.load(r["photo"]))
        assert abs(r["ambient_share"] - expected) <= 0.05, (r["ambient_share"], expected)
        assert r["ambient_share"] <= std.AMBIENT_MAX, r


def test_ambient_check_with_a_high_share_warns_with_both_percentages():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.8), printer):
        r = tool.capture_photo("P/1", 2, 2, ambient_check=True, user_permission=True)
        expected = std.ambient_share(source.load(r["dark_photo"]), source.load(r["photo"]))
    assert expected > std.AMBIENT_MAX, expected
    assert f"{expected:.0%}" in r["warning"] and f"{std.AMBIENT_MAX:.0%}" in r["warning"], r


def test_ambient_check_with_the_light_off_before_switches_on_then_back_off():
    printer = FakePrinter(on=False)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.2), printer):
        r = tool.capture_photo("P/1", 2, 2, ambient_check=True, user_permission=True)
        assert "error" not in r, r
        assert printer.sets == [True, False], printer.sets
        assert r["chamber_light_on"] is True, r


def test_ambient_check_without_a_printer_session_says_not_connected():
    with _dirs(), _rig(FakeCamera(PLATE), None):
        r = tool.capture_photo("P/1", 2, 1, ambient_check=True, user_permission=True)
    assert r == {"error": "Printer 'P/1' not connected"}, r


def test_a_light_that_cannot_be_switched_is_reported_and_nothing_raises():
    printer = StuckPrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer), printer):
        r = tool.capture_photo("P/1", 2, 1, ambient_check=True, user_permission=True)
    assert "may not be as it was" in r.get("error", "") and "set_chamber_light" in r["error"], r


def test_pictures_that_cannot_be_compared_keep_the_photo_and_say_the_light_was_not_measured():
    printer = FakePrinter(on=True)
    camera = FakeCamera(PLATE, printer, dark=0.2)

    def snap(name, **kw):  # the camera sends a smaller picture while the light is off
        camera.base = PLATE if printer.light_state else PLATE[:-32]
        return camera(name, **kw)

    with _dirs(), _rig(snap, printer):
        r = tool.capture_photo("P/1", 2, 2, ambient_check=True, user_permission=True)
        assert "error" not in r and r["ambient_share"] is None and len(r["repeats"]) == 2, r
        assert "not measured" in r["warning"] and "not the same size" in r["warning"], r["warning"]
        assert source.find(r["photo"]).is_file() and printer.light_state is True, printer.sets
        judged = tool.judge_flow_tiles(r["photo"], PLATE_BOXES, 0.4)
    assert judged["strict"] == std.AMBIENT_INFLATES and judged["ambient_share"] is None, judged


# judge_flow_tiles


def test_an_uploaded_picture_is_judged_as_before_with_the_new_keys_at_their_defaults():
    with _dirs() as d:
        PLATE_IMG.save(d.up / "upload.png")
        r = tool.judge_flow_tiles("upload.png", PLATE_BOXES, 0.4)
        expected, _, _ = T.analyse(source.load("upload.png"), PLATE_BOXES, 0.4)
    assert "error" not in r, r
    assert r["grade"] == expected["grade"] and r["tiles"] == expected["tiles"], r
    assert r["more_open"] == expected["more_open"] and r["cannot_separate"] == expected["cannot_separate"], r
    assert r["strict"] == 1.0 and r["ambient_share"] is None, r
    assert r["repeats"] == {"photos": 1, "flipped": []}, r["repeats"]
    assert not any(c["check"] == "other light" for c in r["checks"]), r["checks"]


def test_a_printer_picture_from_one_burst_without_an_ambient_check_is_strict_and_says_why():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer), printer):
        shot = tool.capture_photo("P/1", 4, 1)
        r = tool.judge_flow_tiles(shot["photo"], PLATE_BOXES, 0.4)
    assert r["strict"] == std.AMBIENT_INFLATES, r
    assert _row(r, "other light")["ok"] is False and "not measured" in _row(r, "other light")["detail"], r["checks"]
    assert _row(r, "repeats")["ok"] is False, r["checks"]
    strict = [w for w in r["warnings"] if "this read is strict" in w]
    assert len(strict) == 1 and "other light was not measured" in strict[0] and "only one burst was taken" in strict[0], strict


def test_a_printer_picture_from_three_bursts_with_low_other_light_is_judged_at_full_strictness():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.2), printer):
        shot = tool.capture_photo("P/1", 2, 3, ambient_check=True, user_permission=True)
        r = tool.judge_flow_tiles(shot["photo"], PLATE_BOXES, 0.4)
    assert "error" not in r, r
    assert r["strict"] == 1.0, r
    assert _row(r, "other light")["ok"] is True, r["checks"]
    assert r["repeats"]["photos"] == 3, r["repeats"]
    assert _row(r, "repeats")["check"] == "repeats", r["checks"]


def test_a_printer_picture_with_high_other_light_is_strict_and_the_warning_names_it():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.8), printer):
        shot = tool.capture_photo("P/1", 2, 3, ambient_check=True, user_permission=True)
        r = tool.judge_flow_tiles(shot["photo"], PLATE_BOXES, 0.4)
        _, _, quads = T.analyse(source.load(shot["photo"]), PLATE_BOXES, 0.4)
        expected = std.ambient_share(source.load(shot["dark_photo"]), source.load(shot["photo"]), quads)
    assert r["strict"] == std.AMBIENT_INFLATES, r
    assert r["ambient_share"] == round(expected, 2), (r["ambient_share"], expected)
    assert any("other light is over the limit" in w for w in r["warnings"]), r["warnings"]


def test_a_dark_picture_is_refused_as_the_photo():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer), printer):
        shot = tool.capture_photo("P/1", 2, 1, ambient_check=True, user_permission=True)
        r = tool.judge_flow_tiles(shot["dark_photo"], PLATE_BOXES, 0.4)
    assert "chamber light off" in r.get("error", ""), r


def test_a_lost_repeat_is_judged_from_the_rest_and_the_loss_is_said():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer), printer):
        shot = tool.capture_photo("P/1", 2, 3)
        source.find(shot["repeats"][0]).unlink()
        r = tool.judge_flow_tiles(shot["photo"], PLATE_BOXES, 0.4)
    assert r["repeats"]["photos"] == 2, r["repeats"]
    assert any("1 of this photo's repeat pictures are gone" in w for w in r["warnings"]), r["warnings"]


def test_two_lost_repeats_are_judged_as_one_burst_and_strict():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.2), printer):
        shot = tool.capture_photo("P/1", 2, 3, ambient_check=True, user_permission=True)
        source.find(shot["repeats"][0]).unlink()
        source.find(shot["repeats"][1]).unlink()
        r = tool.judge_flow_tiles(shot["photo"], PLATE_BOXES, 0.4)
    assert r["repeats"]["photos"] == 1, r["repeats"]
    assert r["strict"] == std.AMBIENT_INFLATES, r
    assert any("only one burst was taken" in w for w in r["warnings"]), r["warnings"]


def test_line_mm_reaches_the_scoring():
    with _dirs() as d:
        PLATE_IMG.save(d.up / "upload.png")
        narrow = tool.judge_flow_tiles("upload.png", PLATE_BOXES, 0.4, line_mm=0.4)
        wide = tool.judge_flow_tiles("upload.png", PLATE_BOXES, 0.4, line_mm=0.8)
    for label in PLATE_BOXES:
        got, once = wide["tiles"][label]["line_px"], narrow["tiles"][label]["line_px"]
        assert abs(got - 2 * once) <= 0.2, (label, got, once)


def test_a_tiles_file_that_is_not_a_plan_is_refused_with_its_reason():
    with _dirs() as d:
        PLATE_IMG.save(d.up / "upload.png")
        (d.up / "notjson.3mf").write_bytes(b"PK\x03\x04 not json")
        (d.up / "list.json").write_text("[1, 2]")
        (d.up / "noline.json").write_text(json.dumps({"nozzle_mm": 0.6, "xy_scale": 1.0, "camera": {"boxes": {}}}))
        (d.up / "nocam.json").write_text(json.dumps({"nozzle_mm": 0.6, "line_mm": 0.6, "xy_scale": 1.0, "camera": None}))
        (d.up / "nosize.json").write_text(json.dumps({"nozzle_mm": 0.6, "line_mm": 0.6, "xy_scale": 1.0, "camera": {"boxes": {}}}))
        for name in ("notjson.3mf", "list.json", "noline.json"):
            r = tool.judge_flow_tiles("upload.png", name)
            assert "is not a tile plan from build_flow_rate_tiles" in r.get("error", ""), (name, r)
        for name in ("nocam.json", "nosize.json"):
            r = tool.judge_flow_tiles("upload.png", name)
            assert "has no camera view for its printer" in r.get("error", ""), (name, r)


def test_the_texts_of_the_tools_changed_here_fit_what_a_client_shows():
    import test_tool_annotations as annotations

    _, tools = annotations._live()
    by_name = {t.name: t for t in tools}
    for name in ("capture_photo", "judge_flow_tiles", "build_flow_rate_tiles", "set_chamber_light"):
        assert len(by_name[name].description) <= 2048, (name, len(by_name[name].description))


# ---- round 2: every line of the merged code pinned by a test that goes red on its own ----

FLIP_LINE = 0.15  # judged at this line width, tile "10" is open at strict 1 and tied at strict 3, nothing else moves
FLIP = {"-5": face(0.2, seed=0), "0": face(0.2, seed=1), "5": face(0.6, seed=2), "10": face(0.9, seed=3)}
FLIP_IMG, FLIP_BOXES = plate(FLIP)
FLIP_ARR = np.asarray(FLIP_IMG)


def _picture(tag, array, facts):
    """A printer picture written into the generated folder under a name the server serves, with its facts. Returns the name."""
    from PIL.PngImagePlugin import PngInfo

    name = f"photo_{tag}_20261224-100000_a1b2c3.png"
    info = PngInfo()
    info.add_text("bambu_mcp", json.dumps({"camera": "printer", "light_on": True} | facts))
    Image.fromarray(np.asarray(array).round().astype("uint8")).save(public_url.GENERATED_DIR / name, pnginfo=info)
    return name


def _flip_judge(name):
    return tool.judge_flow_tiles(name, FLIP_BOXES, 0.4, line_mm=FLIP_LINE)


def _strict_lists():
    """(more_open at strict 1, more_open at strict 3) of the flip picture, computed from the tile scores directly."""
    return (T.analyse(FLIP_IMG, FLIP_BOXES, 0.4, FLIP_LINE, 1.0)[0]["more_open"],
            T.analyse(FLIP_IMG, FLIP_BOXES, 0.4, FLIP_LINE, std.AMBIENT_INFLATES)[0]["more_open"])


def test_the_capture_share_is_the_measured_share_of_the_two_saved_pictures():
    printer = FakePrinter(on=True)
    with _dirs(), _rig(FakeCamera(PLATE, printer, dark=0.2), printer):
        r = tool.capture_photo("P/1", 2, 2, ambient_check=True, user_permission=True)
        expected = std.ambient_share(source.load(r["dark_photo"]), source.load(r["photo"]))
    assert expected > 0.01, expected
    assert r["ambient_share"] == round(expected, 2), (r["ambient_share"], expected)


def test_a_single_burst_is_scored_at_strict_so_a_tile_open_only_at_strict_1_is_not_listed_open():
    with _dirs():
        solo = _picture("solo", FLIP_ARR, {})
        r = _flip_judge(solo)
    open_at_1, open_at_3 = _strict_lists()
    assert "10" in open_at_1 and "10" not in open_at_3, (open_at_1, open_at_3)
    assert r["strict"] == std.AMBIENT_INFLATES and r["more_open"] == open_at_3, r


def test_strict_reaches_each_repeat_so_a_tile_open_only_at_strict_1_is_not_listed_open_in_the_consensus():
    with _dirs():
        reps = [_picture("rep1", FLIP_ARR, {}), _picture("rep2", FLIP_ARR, {})]
        main = _picture("main", FLIP_ARR, {"repeats": reps})
        r = _flip_judge(main)
    open_at_1, open_at_3 = _strict_lists()
    assert "10" in open_at_1 and "10" not in open_at_3, (open_at_1, open_at_3)
    assert r["repeats"]["photos"] == 2 and r["strict"] == std.AMBIENT_INFLATES, r
    assert r["more_open"] == open_at_3, r["more_open"]


def test_line_mm_reaches_the_repeats_not_only_the_main_picture():
    with _dirs():
        reps = [_picture("rep1", FLIP_ARR, {}), _picture("rep2", FLIP_ARR, {})]
        main = _picture("main", FLIP_ARR, {"repeats": reps})
        r = _flip_judge(main)
    expected = T.analyse(FLIP_IMG, FLIP_BOXES, 0.4, FLIP_LINE, std.AMBIENT_INFLATES)[0]["tiles"]
    for label in FLIP_BOXES:
        assert r["tiles"][label]["line_px"] == expected[label]["line_px"], (label, r["tiles"][label], expected[label])


def test_a_single_repeat_is_not_a_burst_so_the_main_picture_is_the_one_judged():
    with _dirs():
        rep = _picture("rep1", PLATE, {})
        main = _picture("main", FLIP_ARR, {"repeats": [rep]})
        r = _flip_judge(main)
    assert r["repeats"] == {"photos": 1, "flipped": []}, r["repeats"]
    assert r["tiles"] == T.analyse(FLIP_IMG, FLIP_BOXES, 0.4, FLIP_LINE, std.AMBIENT_INFLATES)[0]["tiles"], r["tiles"]


def test_other_light_is_measured_on_the_tiles_and_not_on_the_bright_surround():
    small = {"-5": face(0.2, line_px=3, seed=0), "0": face(0.2, line_px=3, seed=1)}
    high, wide = small["-5"].shape
    lit = np.full((400, 700, 3), 230, np.uint8)  # a bright surround that the dark picture leaves alone
    boxes = {"-5": [20, 20, 20 + wide, 20 + high], "0": [20, 200, 20 + wide, 200 + high]}
    for label, (x0, y0, x1, y1) in boxes.items():
        lit[y0:y1, x0:x1] = np.dstack([small[label]] * 3)
    dark = lit.copy()
    for x0, y0, x1, y1 in boxes.values():
        dark[y0:y1, x0:x1] = (dark[y0:y1, x0:x1] * 0.2).round().astype(np.uint8)
    with _dirs():
        reps = [_picture("rep1", lit, {}), _picture("rep2", lit, {})]
        dark_name = _picture("dark", dark, {"light_on": False})
        main = _picture("main", lit, {"repeats": reps, "dark_photo": dark_name})
        r = tool.judge_flow_tiles(main, boxes, 0.4)
    _, _, quads = T.analyse(Image.fromarray(lit), boxes, 0.4)
    expected = std.ambient_share(Image.fromarray(dark), Image.fromarray(lit), quads)
    assert expected <= std.AMBIENT_MAX, expected
    assert r["ambient_share"] == round(expected, 2), (r["ambient_share"], expected)
    assert _row(r, "other light")["ok"] is True and r["strict"] == 1.0, (r["checks"], r["strict"])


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
