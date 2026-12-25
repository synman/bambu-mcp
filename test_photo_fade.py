"""The glare-free capture: which frames of a blinking lamp are kept, the light it leaves, and the tool around it.

A fake camera answers a fake lamp: one frame that fades and one that is dark for every off pulse, lit frames between. So the
right answer is known. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_photo_fade.py
"""

import io
import json
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402

import tools.camera as cam  # noqa: E402
from photo import fade, source, standard as std  # noqa: E402
from test_flow_camera_wiring import PLATE, PLATE_BOXES, _dirs, sm, tool  # noqa: E402

SIZE = (120, 80)  # width, height
LEFT, RIGHT = [(10, 10), (50, 10), (50, 70), (10, 70)], [(70, 10), (110, 10), (110, 70), (70, 70)]
TILES = [LEFT, RIGHT]


def scene(left=140, right=140, spot=0, right_spot=0):
    """A picture of two tiles with flat levels, and `spot` rows of pure white across the middle of each."""
    a = np.full((SIZE[1], SIZE[0], 3), 90.0, np.float32)
    a[10:71, 10:51], a[10:71, 70:111] = left, right
    if spot:
        a[30:30 + spot, 10:51] = 255
    if right_spot:
        a[30:30 + right_spot, 70:111] = 255
    return a


LIT = scene(spot=12, right_spot=12)      # a fifth of each tile is blown out
FADED, OFF = scene(70, 70), scene(6, 6)


class Rig:
    """A lamp and the camera that sees it. `make(k)` gives the pictures the k-th off pulse causes, in order."""

    def __init__(self, make=None, lit=LIT, glare_nodes=("lamp",), frames=10_000, fail_after=None):
        self.make = make or (lambda k: [FADED, OFF])
        self.lit, self.glare_nodes, self.left, self.fail_after = lit, glare_nodes, frames, fail_after
        self.sets, self.blinks, self.on, self.sent = [], 0, set(), 0

    def switch(self, on, node):
        self.sets.append((on, node))
        if self.fail_after is not None and len(self.sets) > self.fail_after:
            raise RuntimeError("bus busy")
        if on:
            self.on = {node}
        else:
            if node in self.on:
                self.blinks += 1
            self.on = set()

    def _send(self, picture):
        self.sent += 1
        full = np.clip(picture + np.random.default_rng(self.sent).normal(0, 0.6, picture.shape), 0, 255).round().astype(np.uint8)
        return full[:, :, 0], lambda: full

    def video(self):
        seen, node = 0, None
        while self.left > 0:
            self.left -= 1
            time.sleep(0.0005)
            if self.on:
                node = next(iter(self.on))
            if self.blinks > seen and node in self.glare_nodes:
                for picture in self.make(seen):
                    yield self._send(picture)
                seen += 1
            else:
                yield self._send(self.lit if node in self.glare_nodes else OFF)


class _quick:
    """Short waits, so no test waits for a lamp."""

    def __enter__(self):
        self.saved = fade.SETTLE_S, fade.OFF_S, fade.ON_S, fade.JITTER_S, source.PAIR_TIME_LIMIT_S
        fade.SETTLE_S, fade.OFF_S, fade.ON_S, fade.JITTER_S = 0.02, 0.001, 0.004, 0.001

    def __exit__(self, *exc):
        fade.SETTLE_S, fade.OFF_S, fade.ON_S, fade.JITTER_S, source.PAIR_TIME_LIMIT_S = self.saved


def catch(rig, want=8, nodes=("lamp",), outlines=TILES, size=SIZE, seconds=5.0):
    with _quick():
        return fade.catch(rig.video(), rig.switch, nodes, want, outlines, size, time.monotonic() + seconds)


def refused(call):
    try:
        call()
    except fade.NotCaught as exc:
        return str(exc)
    raise AssertionError("nothing was refused")


def level(picture, tile=LEFT):
    (x0, y0), _, (x1, y1), _ = tile
    return float(picture[y0 + 2:y1 - 2, x0 + 2:x1 - 2].mean())


# which frames are kept


def test_only_the_fading_frames_are_kept_and_the_glare_is_gone():
    got = catch(Rig())
    assert len(got.frames) == 8, len(got.frames)
    assert all(abs(level(f) - 70) < 1 for f in got.frames), [level(f) for f in got.frames]
    assert 0.15 < got.before < 0.25 and got.after == 0.0, got


def test_the_darkest_frames_are_the_dark_pictures():
    got = catch(Rig(lambda k: [FADED, scene(6 + k % 3 * 4, 6)]))
    assert len(got.dark) == fade.DARK_FRAMES == 4
    assert all(level(d) < 8 for d in got.dark[:2]), [level(d) for d in got.dark]
    assert level(got.dark[-1]) < 20


def test_a_frame_with_one_dark_tile_is_not_kept():
    got = catch(Rig(lambda k: [FADED if k % 2 else scene(70, 6), OFF]))
    assert all(abs(level(f, RIGHT) - 70) < 1 for f in got.frames), [level(f, RIGHT) for f in got.frames]


def test_a_frame_that_keeps_glare_on_one_tile_is_not_kept():
    got = catch(Rig(lambda k: [FADED if k % 2 else scene(70, 70, right_spot=12), OFF]))
    assert all(f[36, 90, 0] < 200 for f in got.frames), [f[36, 90, 0] for f in got.frames]


def test_a_little_glare_left_is_allowed():
    """One white row in a 12 row patch is under the limit; three rows are over it."""
    assert 1 / 12 < fade.CLEAR < 3 / 12
    assert len(catch(Rig(lambda k: [scene(70, 70, spot=1), OFF])).frames) == 8
    assert "only 0 frames" in refused(lambda: catch(Rig(lambda k: [scene(70, 70, spot=3), OFF]), seconds=0.5))


def test_a_tile_with_no_glare_of_its_own_does_not_block_the_rest():
    got = catch(Rig(lit=scene(spot=12)))
    assert len(got.frames) == 8 and 0.05 < got.before < 0.15, got.before


def test_a_white_speck_on_a_tile_with_no_glare_does_not_block_the_rest():
    speck = scene(70, 70)
    speck[20, 80:85] = 255
    assert 0 < 5 / (41 * 61) < fade.MIN_GLARE
    assert len(catch(Rig(lambda k: [speck, OFF], lit=scene(spot=12))).frames) == 8


def test_a_picture_sent_twice_counts_once():
    class Twice(Rig):
        def video(self):
            for grey, full in super().video():
                yield grey, full
                yield grey.copy(), full

    got = catch(Twice())
    assert len({f.tobytes() for f in got.frames}) == len(got.frames) == 8


def test_with_other_light_on_the_plate_a_dark_frame_is_not_taken_for_a_fading_one():
    """Other light at 90 of 140 is a third of the settled light: far over the lit limit, yet the lamp is off."""
    glow = scene(90, 90)
    got = catch(Rig(lambda k: [glow, scene(115, 115), glow]))
    assert all(abs(level(f) - 115) < 1 for f in got.frames), [level(f) for f in got.frames]


def test_a_frame_with_almost_no_lamp_in_it_is_not_kept():
    grain = scene(24, 24)  # about a fiftieth of the settled light
    assert (std.to_linear(24 / 255) - std.to_linear(6 / 255)) / std.to_linear(140 / 255) < fade.LIT
    got = catch(Rig(lambda k: [OFF, grain, FADED]))
    assert all(abs(level(f) - 70) < 1 for f in got.frames), [level(f) for f in got.frames]


# which lamp, and when it gives up


def test_the_lamps_are_tried_in_order_and_only_the_one_that_glares_blinks():
    rig = Rig(glare_nodes=("",))
    catch(rig, nodes=("second", ""))
    assert rig.sets[:4] == [(False, ""), (True, "second"), (False, ""), (True, "")], rig.sets[:4]
    assert {node for _on, node in rig.sets[4:]} == {""}, rig.sets[4:8]


def test_a_lamp_that_glares_stops_the_search():
    rig = Rig()
    catch(rig, nodes=("lamp", "other"))
    assert not any(node == "other" for _on, node in rig.sets), rig.sets[:6]


def test_no_glare_is_refused_and_nothing_blinks():
    rig = Rig(lit=scene())
    assert "no glare to clear" in refused(lambda: catch(rig))
    assert rig.sets == [(False, ""), (True, "lamp")], rig.sets


def test_outlines_for_another_picture_size_are_refused():
    assert "for a 100 x 80 picture and the camera sends 120 x 80" in refused(lambda: catch(Rig(), size=(100, 80)))


def test_no_size_means_the_outlines_fit_the_picture():
    assert len(catch(Rig(), size=None).frames) == 8


def test_no_tile_or_a_tile_outside_the_picture_is_refused():
    away = [(300, 300), (340, 300), (340, 340), (300, 340)]
    for outlines in ([], [LEFT, away]):
        assert "outside the picture" in refused(lambda o=outlines: catch(Rig(), outlines=o))


def test_too_few_frames_at_the_time_limit_is_refused():
    text = refused(lambda: catch(Rig(lambda k: [OFF, FADED] if k < 3 else [OFF]), seconds=0.4))
    assert text == f"only 3 frames were caught as the lamp faded and {fade.MIN_FRAMES} are needed: try again", text


def test_the_time_limit_keeps_what_was_caught():
    got = catch(Rig(lambda k: [OFF, FADED] if k < fade.MIN_FRAMES else [OFF]), want=24, seconds=0.6)
    assert len(got.frames) == fade.MIN_FRAMES


def test_a_video_that_stops_is_refused():
    with _quick():
        rig = Rig(frames=3)
        fade.SETTLE_S = 5.0
        assert "video stopped" in refused(lambda: fade.catch(rig.video(), rig.switch, ("lamp",), 8, TILES, SIZE, time.monotonic() + 9))


def test_a_lamp_that_cannot_be_switched_while_it_blinks_is_raised_at_once():
    began = time.monotonic()
    try:
        catch(Rig(fail_after=6))
    except RuntimeError as exc:
        assert str(exc) == "bus busy" and time.monotonic() - began < 3
    else:
        raise AssertionError("the fault was lost")


def test_the_reference_is_the_last_second_before_the_blinking():
    """The gain is still falling at first, so the early frames read far brighter than the settled ones."""
    clock = [0.0]

    def video():
        while True:
            clock[0] += 0.25
            yield np.full((4, 4), 250 if clock[0] < 5.0 else 100, np.uint8), None

    assert float(fade._settled(video(), lambda: clock[0]).mean()) == 100.0 and clock[0] == fade.SETTLE_S == 6.0


# the pictures and the light


def without_glare(rig, was_on, frames=4, bursts=3):
    with _quick():
        return source.without_glare("P/1", rig.video(), rig.switch, ("lamp",), was_on, frames, bursts, TILES, SIZE)


def test_the_pictures_are_saved_with_their_facts():
    with _dirs():
        r = without_glare(Rig(), True)
        assert r["frames_averaged"] == r["frames_taken"] == 12 and len(r["repeats"]) == 3, r
        assert (r["width"], r["height"]) == SIZE and r["glare_before"] > 0.1 and r["glare_after"] == 0.0, r
        facts = source.facts(r["photo"])
        assert facts["light_on"] is True and facts["glare_cleared"] is True and facts["camera"] == "printer", facts
        assert facts["dark_photo"] == r["dark_photo"] and facts["repeats"] == r["repeats"], facts
        assert source.facts(r["dark_photo"])["light_on"] is False
        assert [source.facts(n)["frames_averaged"] for n in r["repeats"]] == [4, 4, 4]
        assert abs(level(np.asarray(source.load(r["photo"]))) - 70) < 1
        assert level(np.asarray(source.load(r["dark_photo"]))) < 8


def test_the_light_ends_as_it_was():
    for was_on, end in ((True, True), (None, True), (False, False)):
        rig = Rig()
        with _dirs():
            without_glare(rig, was_on)
        assert rig.sets[-1] == (end, ""), (was_on, rig.sets[-1])


def test_the_light_ends_as_it_was_when_nothing_is_caught():
    for was_on in (True, False):
        rig = Rig(lit=scene())
        with _dirs():
            assert "no glare" in refused(lambda r=rig, w=was_on: without_glare(r, w))
        assert rig.sets[-1] == (was_on, ""), rig.sets


def test_the_catch_stops_at_the_shared_time_limit():
    with _dirs(), _quick():
        source.PAIR_TIME_LIMIT_S, rig = 0.3, Rig(lambda k: [OFF])
        began = time.monotonic()
        text = refused(lambda: source.without_glare("P/1", rig.video(), rig.switch, ("lamp",), True, 4, 3, TILES, SIZE))
        assert "only 0 frames" in text and time.monotonic() - began < 3


# the tool


class Printer:
    """A printer whose light commands drive the fake lamp."""

    def __init__(self, rig, on=True):
        self.rig, self._on, self._light_state = rig, on, "on" if on else "off"

    @property
    def light_state(self):
        return self._on

    @light_state.setter
    def light_state(self, on):
        self.rig.switch(on, "")

    def send_anything(self, message):
        system = json.loads(message)["system"]
        assert system["command"] == "ledctrl", system
        self.rig.switch(system["led_mode"] == "on", system["led_node"])


class _printer:
    """A printer session with this rig as its lamp and its video."""

    def __init__(self, rig, on=True, video=None):
        self.rig, self.on, self.video = rig, on, video or (lambda printer: rig.video())

    def __enter__(self):
        self.quick, self.saved = _quick(), (sm.get_printer, cam._video)
        self.quick.__enter__()
        printer = Printer(self.rig, self.on)
        sm.get_printer, cam._video = (lambda name: printer), self.video

    def __exit__(self, *exc):
        self.quick.__exit__(*exc)
        sm.get_printer, cam._video = self.saved


BOXES = {"0": [10, 10, 50, 70], "5": [70, 10, 110, 70]}
H2D = "chamber_light2"


def test_the_tool_blinks_the_second_lamp_and_answers_with_every_field():
    rig = Rig(glare_nodes=(H2D,))
    with _dirs(), _printer(rig, on=False):
        r = tool.capture_photo("P/1", 4, 3, clear_glare=BOXES, user_permission=True)
        expected = std.ambient_share(source.load(r["dark_photo"]), source.load(r["photo"]), TILES)
    assert r["frames_averaged"] == 12 and r["chamber_light_on"] is True and "still" not in r and "warning" not in r, r
    assert r["ambient_share"] == round(expected, 2) < 0.1, (r["ambient_share"], expected)
    assert (True, H2D) in rig.sets and rig.sets[-1] == (False, ""), rig.sets[-2:]
    for key in r:
        assert key in tool.capture_photo.__doc__, key


def test_a_printer_without_that_lamp_blinks_them_all():
    rig = Rig(glare_nodes=("",))
    with _dirs(), _printer(rig):
        r = tool.capture_photo("P/1", 4, 2, clear_glare=BOXES, user_permission=True)
    assert "error" not in r and rig.blinks >= 8, r


def test_the_other_light_is_measured_on_the_tiles_only():
    """Everything but the one tile asked for glows with the lamp off too."""
    with _dirs(), _printer(Rig(lambda k: [FADED, scene(6, 70)], glare_nodes=(H2D,))):
        r = tool.capture_photo("P/1", 4, 2, clear_glare={"0": BOXES["0"]}, user_permission=True)
        whole = std.ambient_share(source.load(r["dark_photo"]), source.load(r["photo"]))
    assert whole > 0.5 > 0.1 > r["ambient_share"], (whole, r["ambient_share"])


def test_without_permission_it_asks_first_and_touches_nothing():
    rig = Rig()
    with _dirs(), _printer(rig):
        assert tool.capture_photo("P/1", clear_glare=BOXES) == {"error": tool.GLARE_GO}
    assert rig.sets == []


def test_a_bad_request_is_refused_before_the_light_is_touched():
    rig = Rig()
    with _dirs(), _printer(rig):
        def ask(clear_glare, frames=8, bursts=3):
            return tool.capture_photo("P/1", frames, bursts, clear_glare=clear_glare, user_permission=True)["error"]
        assert "at least 6" in ask(BOXES, 5, 1) and "no file named" in ask("gone.json")
        assert "file name or {label: box}" in ask([LEFT]) and "give [left, top, right, bottom]" in ask({"0": [1, 2]})
    assert rig.sets == []


def test_a_camera_with_no_video_is_refused_before_the_light_is_touched():
    rig, saved = Rig(), cam.get_protocol
    cam.get_protocol = lambda printer: "tcp_tls"
    try:
        with _dirs(), _printer(rig, video=cam._video):
            r = tool.capture_photo("P/1", clear_glare=BOXES, user_permission=True)
    finally:
        cam.get_protocol = saved
    assert "sends no video" in r.get("error", "") and rig.sets == [], (r, rig.sets)


def test_nothing_caught_is_a_plain_answer_with_the_light_back():
    rig = Rig(lit=scene(), glare_nodes=(H2D, ""))
    with _dirs(), _printer(rig):
        r = tool.capture_photo("P/1", clear_glare=BOXES, user_permission=True)
    assert "no glare to clear" in r["error"] and "may not be as it was" not in r["error"], r
    assert rig.sets[-1] == (True, "")


def test_a_light_that_fails_is_said_and_the_camera_code_is_hidden():
    def video(printer):
        raise RuntimeError("cannot open rtsps://bblp:12345678@printer:322/x")
        yield

    with _dirs(), _printer(Rig(), video=video):
        r = tool.capture_photo("P/1", clear_glare=BOXES, user_permission=True)
    assert "may not be as it was" in r["error"] and "12345678" not in r["error"] and "rtsps://bblp:" in r["error"], r


def test_the_video_is_closed_when_the_capture_ends():
    rig, closed, live = Rig(glare_nodes=(H2D,)), [], []

    def video(printer):
        def frames():
            try:
                yield from rig.video()
            finally:
                closed.append(True)
        live.append(frames())
        return live[0]

    with _dirs(), _printer(rig, video=video):
        assert "error" not in tool.capture_photo("P/1", 4, 2, clear_glare=BOXES, user_permission=True)
        assert closed == [True] and live


def test_a_tile_plan_gives_the_outlines_and_its_picture_size():
    plan = {"nozzle_mm": 0.6, "line_mm": 0.72, "xy_scale": 1.0, "camera": {
        "picture": list(SIZE), "out_of_view": ["9"], "boxes": {"0": LEFT, "5": RIGHT, "9": [[0, 0], [5, 0], [5, 5], [0, 5]]}}}
    with _dirs() as d:
        (d.up / "mat.flow_tiles.json").write_text(json.dumps(plan))
        outlines, size = tool._outlines("mat.flow_tiles.json")
        assert [[tuple(p) for p in q] for q in outlines] == TILES and list(size) == list(SIZE), (outlines, size)
        with _printer(Rig(glare_nodes=(H2D,))):
            r = tool.capture_photo("P/1", 4, 2, clear_glare="mat.flow_tiles.json", user_permission=True)
        assert "error" not in r, r


def test_judge_flow_tiles_reads_the_picture_at_full_strictness():
    """The real tile faces under a lamp that blows part of each out: the judge must score every tile from the faded frames."""
    lit = np.clip(PLATE * 1.2, 0, 255)
    for x0, y0, x1, y1 in PLATE_BOXES.values():
        lit[y0 + 10:y0 + 40, x0:x1] = 255
    with _dirs(), _printer(Rig(lambda k: [PLATE * 0.8, PLATE * 0.03], lit=lit, glare_nodes=(H2D,))):
        shot = tool.capture_photo("P/1", 2, 3, clear_glare=PLATE_BOXES, user_permission=True)
        assert "error" not in shot, shot
        r = tool.judge_flow_tiles(shot["photo"], PLATE_BOXES, 0.4)
    assert r["left_out"] == {} and r["strict"] == 1.0 and r["repeats"]["photos"] == 3, r
    assert "-5" in r["more_open"] and "5" not in r["more_open"], r


# the video


def movie(count=6, size=(64, 48)):
    """A small MP4 whose frames get brighter one by one."""
    import av

    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4", options={"movflags": "frag_keyframe+empty_moov"}) as out:
        stream = out.add_stream("mpeg4", rate=25)
        stream.width, stream.height, stream.pix_fmt = *size, "yuv420p"
        for k in range(count):
            for packet in stream.encode(av.VideoFrame.from_ndarray(np.full((size[1], size[0], 3), 40 + 30 * k, np.uint8), format="rgb24")):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    return buf.getvalue()


class Response(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status


class _source:
    """A printer whose live camera relay sends this response, or that has no relay."""

    def __init__(self, response=None):
        self.closed = []
        conn = types.SimpleNamespace(close=lambda: self.closed.append(True))
        self.relay = types.SimpleNamespace(open_stream=lambda: (conn, response)) if response is not None else None
        self.printer = types.SimpleNamespace(config=types.SimpleNamespace(hostname="printer.example", access_code="12345678"))

    def __enter__(self):
        self.saved = cam.get_protocol, cam.mse_relay.for_host
        cam.get_protocol, cam.mse_relay.for_host = (lambda p: "rtsps"), (lambda host: self.relay)
        return self

    def __exit__(self, *exc):
        cam.get_protocol, cam.mse_relay.for_host = self.saved


def test_a_running_streams_relay_gives_every_frame_in_grey_and_colour():
    with _source(Response(movie())) as s:
        got = [(grey, full()) for grey, full in list(cam._video(s.printer))]  # each colour picture asked for later
    assert len(got) == 6 and s.closed == [True], (len(got), s.closed)
    assert got[0][0].shape == (48, 64) and got[0][1].shape == (48, 64, 3)
    levels = [float(full.mean()) for _grey, full in got]
    assert levels == sorted(levels) and levels[-1] - levels[0] > 100, levels
    assert all(abs(float(grey.mean()) - float(full.mean())) < 6 for grey, full in got)


def test_a_relay_that_answers_no_video_is_an_error_and_is_closed():
    with _source(Response(b"busy", 503)) as s:
        try:
            next(cam._video(s.printer))
        except RuntimeError as exc:
            assert "answered 503" in str(exc)
        else:
            raise AssertionError("the relay's refusal was lost")
    assert s.closed == [True]


def test_a_damaged_packet_is_skipped():
    import av

    class Packet:
        def __init__(self, pictures):
            self.pictures = pictures

        def decode(self):
            if self.pictures is None:
                raise av.error.InvalidDataError(1, "broken")
            return self.pictures

    class Container:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            opened.append("closed")

        def demux(self, video):
            picture = types.SimpleNamespace(to_ndarray=lambda format: format)
            return iter([Packet([picture]), Packet(None), Packet([picture, picture])])

    opened, saved = [], av.open
    av.open = lambda url, **kw: (opened.append((url, kw)), Container())[1]
    try:
        with _source() as s:
            got = [(grey, full()) for grey, full in cam._video(s.printer)]
    finally:
        av.open = saved
    assert got == [("gray", "rgb24")] * 3, got
    (url, kw), closed = opened
    assert url == "rtsps://bblp:12345678@printer.example:322/streaming/live/1" and closed == "closed", opened
    assert kw["options"]["rtsp_transport"] == "tcp" and kw["timeout"], kw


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
