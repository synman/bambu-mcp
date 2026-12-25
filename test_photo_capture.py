"""The still-frame rule, the burst repeats, the facts in the PNG and the dark-then-lit light cycle.

A fake camera feeds known pictures, so the right answer is known. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_photo_capture.py
"""

import base64
import io
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
from PIL.PngImagePlugin import PngInfo  # noqa: E402

import api_server  # noqa: E402
import public_url  # noqa: E402
import tools.camera as cam  # noqa: E402
from photo import source  # noqa: E402


def grey(value, size=(64, 48)):
    return Image.new("RGB", size, (value,) * 3)


def encoded(img, n=0):
    """One snapshot answer. `n` makes its bytes differ from the last one's, as a live camera's always do."""
    buf, info = io.BytesIO(), PngInfo()
    info.add_text("frame", str(n))
    img.save(buf, "PNG", pnginfo=info)
    return {"data_uri": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}


def camera(make):
    """A get_snapshot stand-in: call n (0 based) returns make(n)."""
    count = [0]

    def snap(name, resolution, quality):
        count[0] += 1
        return encoded(make(count[0] - 1), count[0])
    return snap


class _fake_camera:
    """Swaps tools.camera.get_snapshot for the block and puts it back."""

    def __init__(self, snap):
        self.snap = snap

    def __enter__(self):
        self.saved = cam.get_snapshot
        cam.get_snapshot = self.snap
        return self

    def __exit__(self, *exc):
        cam.get_snapshot = self.saved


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


def test_still_frames_with_compression_like_noise_are_all_kept():
    rng = np.random.default_rng(1)
    base = rng.integers(0, 256, (96, 96)).astype(float)
    frames, greys = [], []
    for _ in range(12):
        # one noise value per pixel, shared by the three colours: the grey level itself carries the noise
        noise = rng.normal(0, 8, (96, 96))
        arr = np.clip(base + noise, 0, 255).round().astype("uint8")
        frames.append(Image.fromarray(np.dstack([arr] * 3)))
        greys.append(arr.astype(float))
    assert any(np.abs(g - greys[-1]).mean() >= 8 for g in greys[:-1]), "the old rule would have dropped a frame"
    assert source.still(frames) == list(range(12)), source.still(frames)


def test_a_square_20_levels_brighter_in_one_frame_drops_only_that_frame():
    frames = []
    for i in range(6):
        a = np.full((64, 64, 3), 100, dtype="uint8")
        if i == 2:
            a[0:32, 0:32] = 120  # one 32 x 32 square, the other three squares equal
        frames.append(Image.fromarray(a))
    assert source.still(frames) == [0, 1, 3, 4, 5], source.still(frames)


class _clock:
    """Replaces time.monotonic with a value the test sets, and puts the real one back."""

    def __init__(self, now):
        self.now = now

    def __enter__(self):
        import time
        self.real = time.monotonic
        time.monotonic = lambda: self.now
        return self

    def __exit__(self, *exc):
        import time
        time.monotonic = self.real


def test_capture_with_a_stop_already_past_still_takes_one_usable_frame():
    with _dirs(), _fake_camera(camera(lambda n: grey(50))):
        r = source.capture("P", 3, 1, stop=-1.0)
        assert r["frames_taken"] == 1 and r["frames_averaged"] == 1, r


def test_lit_and_dark_hands_one_stop_time_to_both_bursts():
    clock = _clock(0.0)
    stops = []
    real = source.capture

    def logged(printer, frames, bursts=1, facts=None, stop=None):
        stops.append(stop)
        out = real(printer, frames, bursts, facts, stop=stop)
        if (facts or {}).get("light_on") is False:
            clock.now += 60  # the camera is slow: the dark burst ends a minute in
        return out

    source.capture = logged
    try:
        with _dirs(), clock, _fake_camera(camera(lambda n: grey(50))):
            r = source.lit_and_dark("P", 3, 1, lambda on: None, True, sleep=lambda s: None)
            assert stops == [50.0, 50.0], stops
            assert r["frames_taken"] == 1, r
    finally:
        source.capture = real


def test_capture_with_no_stop_takes_every_frame_while_the_clock_does_not_move():
    with _dirs(), _clock(0.0), _fake_camera(camera(lambda n: grey(50))):
        r = source.capture("P", 3, 1)
        assert r["frames_taken"] == 3, r


def test_a_frame_with_one_bright_patch_is_dropped_and_the_mean_leaves_it_out():
    rng = np.random.default_rng(2)
    arrs = []
    for i in range(5):
        a = (100 + rng.normal(0, 1, (96, 96))).round().clip(0, 255)
        if i == 3:
            a[0:32, 0:32] += 20
        arrs.append(a.astype("uint8"))
    frames = [Image.fromarray(np.dstack([a] * 3)) for a in arrs]
    assert source.still(frames) == [0, 1, 2, 4], source.still(frames)
    mean, kept = source.stack(frames)
    assert kept == 4
    expected = np.mean([arrs[i].astype(np.float32) for i in (0, 1, 2, 4)], axis=0)
    assert np.allclose(mean[..., 0], expected, atol=1e-3)


def test_an_all_black_last_frame_drops_only_itself():
    rng = np.random.default_rng(3)
    frames = [Image.fromarray(np.dstack([(120 + rng.normal(0, 1, (48, 64))).round().clip(0, 255).astype("uint8")] * 3))
              for _ in range(4)]
    frames.append(grey(0, (64, 48)))
    assert source.still(frames) == [0, 1, 2, 3], source.still(frames)


def test_two_frames_that_differ_everywhere_keep_only_the_last():
    assert source.still([grey(0), grey(255)]) == [1]


def test_each_repeat_averages_its_own_stretch_of_time():
    # snapshot 0 is the first frame the camera drops; the kept frames are cut into three runs, in the order taken
    greys = [250, 100, 102, 104, 106, 101, 103]
    with _dirs(), _fake_camera(camera(lambda n: grey(greys[n]))):
        r = source.capture("My Printer/1", 2, 3)
        assert len(r["repeats"]) == 3 and r["still"] is True, r
        for k, name in enumerate(r["repeats"]):
            assert f"-r{k + 1}_" in name, name
            assert public_url.generated_file(name) is not None, name
        assert public_url.generated_file(r["photo"]) is not None
        assert (r["frames_averaged"], r["frames_taken"]) == (6, 6), r
        assert list(np.asarray(source.load(r["photo"]))[5, 5]) == [103] * 3
        # repeat 1 = frames 100, 102; repeat 2 = 104, 106; repeat 3 = 101, 103
        for k, name in enumerate(r["repeats"]):
            assert list(np.asarray(source.load(name))[5, 5]) == [[101, 105, 102][k]] * 3, (name, k)


class _quick_waits:
    """No wait between two looks at a slow camera; the clock moves one second per look instead."""

    def __init__(self, clock=None):
        self.clock, self.waits = clock, 0

    def __enter__(self):
        import time
        self.real = time.sleep

        def sleep(seconds):
            assert seconds == source.SAME_WAIT_S, seconds
            self.waits += 1
            if self.clock:
                self.clock.now += 1.0
        time.sleep = sleep
        return self

    def __exit__(self, *exc):
        import time
        time.sleep = self.real


def test_a_picture_a_slow_camera_sends_again_is_not_a_second_frame():
    greys = [90, 90, 90, 100, 100, 100, 104, 104, 102, 106]  # each value is one camera picture, sent one to three times
    with _dirs(), _quick_waits() as waits, _fake_camera(lambda *a, **k: encoded(grey(greys.pop(0)))):
        r = source.capture("P", 2, 2)
        assert (r["frames_taken"], r["frames_averaged"], len(r["repeats"])) == (4, 4, 2), r
        assert waits.waits == 5 and greys == [], (waits.waits, greys)
        assert [np.asarray(source.load(n))[5, 5, 0] for n in r["repeats"]] == [102, 104], r["repeats"]
        assert np.asarray(source.load(r["photo"]))[5, 5, 0] == 103


def test_a_slow_camera_out_of_time_gives_the_frames_it_had():
    clock, shown = _clock(0.0), [0]

    def snap(*a, **k):
        shown[0] += 1
        return encoded(grey(100), shown[0] // 10)  # a new picture every ten looks

    with _dirs(), clock, _quick_waits(clock), _fake_camera(snap):
        r = source.capture("P", 8, 3)
    assert 2 <= r["frames_taken"] <= 6 and r["frames_averaged"] == r["frames_taken"], r


def test_a_camera_stuck_on_one_picture_is_an_error_and_not_an_endless_wait():
    clock = _clock(0.0)
    with _dirs(), clock, _quick_waits(clock), _fake_camera(lambda *a, **k: encoded(grey(100))):
        r = source.capture("P", 8, 3)
        assert "its stream is stuck" in r.get("error", ""), r
        assert source.TIME_LIMIT_S <= clock.now <= source.TIME_LIMIT_S + 2, clock.now
        assert list(public_url.GENERATED_DIR.iterdir()) == []


def test_facts_round_trip_through_the_png_text_chunk():
    # 5 snapshots: the first is dropped, the last (250) moved, so 3 frames are kept and deal 2 + 1
    greys = [90, 90, 90, 90, 250]
    with _dirs(), _fake_camera(camera(lambda n: grey(greys[n]))):
        r = source.capture("P", 2, 2, {"note": "x"})
        assert (r["frames_averaged"], r["frames_taken"], r["still"]) == (3, 4, False), r
        f = source.facts(r["photo"])
        assert f["note"] == "x" and f["frames_averaged"] == 3, f
        assert f["frames_taken"] == 4 and f["repeats"] == r["repeats"], f
        assert len(f["repeats"]) == 2, f
        for name, averaged in zip(r["repeats"], (2, 1)):
            rf = source.facts(name)
            assert rf.get("repeats", []) == [], rf
            assert rf["note"] == "x", rf
            assert rf["frames_averaged"] == averaged, (name, rf)
        plain = Image.new("RGB", (8, 8), (1, 2, 3))
        plain.save(public_url.GENERATED_DIR / "photo_plain_20260101-000000_abcdef.png")
        assert source.facts("photo_plain_20260101-000000_abcdef.png") == {}
        for i, raw in enumerate(["[1, 2]", "5", '"text"', "not json {"]):
            info = PngInfo()
            info.add_text(source.FACTS_KEY, raw)
            name = f"photo_chunk{i}_20260101-000000_abcdef.png"
            Image.new("RGB", (8, 8)).save(public_url.GENERATED_DIR / name, pnginfo=info)
            assert source.facts(name) == {}, (raw, source.facts(name))
        try:
            source.facts("photo_missing_20260101-000000_abcdef.png")
            raise AssertionError("a missing name must raise ValueError")
        except ValueError:
            pass


def test_lit_and_dark_keeps_the_light_as_it_was_on_every_path():
    for was_on in (True, False, None):
        for mode in ("good", "dark_error", "lit_error", "capture_raises", "switch_raises"):
            events, switches, real = [], [], source.capture

            def switch(on):
                switches.append(on)
                events.append(("switch", on))
                if mode == "switch_raises" and len(switches) == 2:
                    raise RuntimeError("switch failed")

            def logged(printer, frames, bursts=1, facts=None, stop=None):
                light = (facts or {}).get("light_on")
                events.append(("capture", light))
                if mode == "dark_error" and light is False:
                    return {"error": "dark boom"}
                if mode == "lit_error" and light is True:
                    return {"error": "lit boom"}
                if mode == "capture_raises" and light is True:
                    raise RuntimeError("capture failed")
                return real(printer, frames, bursts, facts, stop=stop)

            source.capture = logged
            try:
                with _dirs(), _fake_camera(camera(lambda n: grey(50))):
                    outcome = "returned"
                    try:
                        source.lit_and_dark("P", 2, 1, switch, was_on,
                                            sleep=lambda s: events.append(("sleep", s)))
                    except RuntimeError:
                        outcome = "raised"
            finally:
                source.capture = real
            tag = f"was_on={was_on} mode={mode}"
            # (i) never the same value twice in a row, but for the second try after a switch that failed
            assert mode == "switch_raises" or all(a != b for a, b in zip(switches, switches[1:])), (tag, switches)
            # (ii) the light ends as it was; a failed dark capture before any switch never calls switch
            target = was_on is not False
            if was_on is False and mode == "dark_error":
                assert switches == [], (tag, switches)
            else:
                assert switches and switches[-1] == target, (tag, switches)
            if mode == "switch_raises":  # the second switch failed: exactly one more try, to put the light back
                assert switches == ([True, False, False] if was_on is False else [False, True, True]), (tag, switches)
            # (iv) a sleep(SETTLE_S) follows each switch that comes before a capture
            for i, e in enumerate(events):
                if e[0] != "switch":
                    continue
                j = i + 1
                while j < len(events) and events[j][0] != "switch":
                    if events[j][0] == "capture":
                        assert events[i + 1] == ("sleep", source.SETTLE_S), (tag, events)
                        break
                    j += 1
            # the exceptions propagate; every other path returns
            expected = "raised" if mode in ("capture_raises", "switch_raises") else "returned"
            assert outcome == expected, (tag, outcome)


def test_a_first_switch_that_fails_is_put_back_and_its_own_error_is_the_one_raised():
    for broken in (1, 2):  # how many switch calls fail: the first alone, or the put-back too
        switches = []

        def switch(on):
            switches.append(on)
            if len(switches) <= broken:
                raise RuntimeError(f"switch {len(switches)} failed")

        with _dirs(), _fake_camera(camera(lambda n: grey(50))):
            try:
                source.lit_and_dark("P", 2, 1, switch, True, sleep=lambda s: None)
                raise AssertionError("the switch error must come out")
            except RuntimeError as exc:
                assert str(exc) == "switch 1 failed", (broken, exc)
        assert switches == [False, True], (broken, switches)


def test_lit_and_dark_facts_name_the_dark_picture():
    switches = []
    with _dirs(), _fake_camera(camera(lambda n: grey(50))):
        r = source.lit_and_dark("P", 2, 1, switches.append, True, {"job": "j1"}, sleep=lambda s: None)
        assert "error" not in r, r
        lit = source.facts(r["photo"])
        dark = source.facts(r["dark_photo"])
        assert lit["light_on"] is True and lit["dark_photo"] == r["dark_photo"] and lit["job"] == "j1", lit
        assert dark["light_on"] is False and dark["job"] == "j1", dark
        assert switches == [False, True], switches


def test_error_dict_passes_through_capture_and_a_size_change_is_an_error():
    with _dirs(), _fake_camera(lambda name, resolution, quality: {"error": "not_connected"}):
        assert source.capture("P", 2) == {"error": "not_connected"}
    sizes = [(64, 48), (64, 48), (32, 24)]
    with _dirs(), _fake_camera(camera(lambda n: grey(50, sizes[n] if n < 3 else (32, 24)))):
        r = source.capture("P", 2)
        assert "picture size" in r.get("error", ""), r


def test_return_keys_repeats_are_empty_for_one_burst_and_still_is_false_when_a_frame_dropped():
    greys = [250, 10, 100, 104, 102]
    with _dirs(), _fake_camera(camera(lambda n: grey(greys[n]))):
        r = source.capture("P", 4)
        assert r["repeats"] == [] and r["still"] is False, r
        assert (r["frames_averaged"], r["frames_taken"]) == (3, 4), r
        assert set(r) >= {"photo", "url", "width", "height", "frames_averaged", "frames_taken", "repeats", "still",
                          "blown_out"}, r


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
