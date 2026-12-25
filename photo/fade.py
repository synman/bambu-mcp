"""A photo without glare: frames caught as the lamp goes off, averaged.

The camera sets its gain for the lit plate and takes about a second to follow a change. When the lamp goes off, the frame
being exposed at that moment gets only part of the light while the gain is still low, so what the lamp had blown out is
not blown out there. Few frames hit that moment and one alone is grainy, so the lamp blinks and the good ones are
averaged. The off pulses are short, so the gain never follows them. Fully dark frames come free: at the same gain they
show how much light is not the lamp's.

The camera reads its rows one after another, so in one frame some tiles can be dark while others are lit. A frame counts
only when every tile is lit and clear.

Measured on one H2D, its second lamp alone: about one frame every two seconds, and the glare on six tiles fell from 2 to 35%
of each tile to under 1%. Pulses of 0.3 seconds or more let the gain rise and spoil the lit frames.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

from photo import standard as std

log = logging.getLogger("bambu_mcp." + __name__)

SETTLE_S = 6.0       # seconds after the lamp comes on before its picture is the reference: the gain has settled
OFF_S = 0.05         # an off pulse, plus the time the command takes
ON_S = 0.6           # the lit time between pulses, so the gain stays where it was
JITTER_S = 0.04      # one frame time at 25 per second: no pulse train may run in step with the shutter
WHITE = 238          # grey level that counts as blown out: it marks the same pixels as a colour channel at 250
MIN_GLARE = 0.005    # share of the tiles that must be blown out for this to help
CLEAR = 0.15         # a frame counts when no tile keeps more than this share of its glare
LIT = 0.05           # and every tile gets at least this share of the lamp's light: under it is grain
DARK_FRAMES = 4      # the darkest ones are kept
MIN_FRAMES = 6       # two for each of three repeat pictures
LIGHT = std.to_linear(np.arange(256) / 255)  # grey level to light


class NotCaught(ValueError):
    """No usable set of frames; the text says why."""


@dataclass
class Caught:
    frames: list      # full pictures in the order they came
    dark: list        # full pictures with the lamp off, at the same gain
    before: float     # share of the tiles that was blown out with the lamp settled
    after: float      # the same in the average of the frames


def _inside(quad, shape):
    """The flat pixel numbers inside one outline."""
    mask = Image.new("1", (shape[1], shape[0]))
    ImageDraw.Draw(mask).polygon([tuple(p) for p in quad], fill=1)
    return np.flatnonzero(np.asarray(mask))


def _settled(video, clock):
    """The mean grey picture of the last second of SETTLE_S."""
    end, total, n = clock() + SETTLE_S, 0.0, 0
    for grey, _full in video:
        now = clock()
        if now >= end - 1.0:
            total, n = total + grey.astype(np.float32), n + 1
        if now >= end:
            return total / n
    raise NotCaught("the camera's video stopped")


def catch(video, switch, nodes, want, outlines, size, stop, clock=time.monotonic, sleep=time.sleep) -> Caught:
    """Blink one lamp until the time `stop` and keep the frames caught while it fades.

    `video` yields (grey picture, function that returns the colour one) as the camera sends them, both full size.
    `outlines` are the corners of each tile in a picture of `size`; no `size` means they fit whatever the camera sends.
    `switch(on, node)` switches one light node, or every node when it is empty. `nodes` are tried in order until one
    blows something out. The caller puts the light back.
    """
    video = iter(video)
    for node in nodes:
        switch(False, "")
        switch(True, node)
        lit = _settled(video, clock)
        if size and (lit.shape[1], lit.shape[0]) != tuple(size):
            raise NotCaught(f"the outlines are for a {size[0]} x {size[1]} picture and the camera sends "
                            f"{lit.shape[1]} x {lit.shape[0]}")
        tiles = [_inside(quad, lit.shape) for quad in outlines]
        if not tiles or not all(t.size for t in tiles):
            raise NotCaught("a tile is outside the picture")
        every, flat = np.concatenate(tiles), lit.ravel()
        before = float((flat[every] >= WHITE).mean())
        if before >= MIN_GLARE:
            break
    else:
        raise NotCaught("nothing on the tiles is blown out, so there is no glare to clear: capture without clear_glare")
    full_lamp = [float(LIGHT[flat[t].round().astype(np.uint8)].mean()) for t in tiles]
    may_stay = [max(MIN_GLARE, CLEAR * float((flat[t] >= WHITE).mean())) for t in tiles]
    done, fault = threading.Event(), []

    def blink():
        try:
            while not done.is_set():
                switch(False, node)
                sleep(OFF_S)
                switch(True, node)
                done.wait(ON_S + random.random() * JITTER_S)
        except Exception as exc:
            log.error("catch: the light could not be switched: %s", type(exc).__name__)
            fault.append(exc)
            done.set()

    frames, dark, total, last = [], [], 0.0, None  # dark: (light, picture), darkest first
    no_lamp = list(full_lamp)  # each tile's light with the lamp off, the least seen so far
    blinker = threading.Thread(target=blink, name="photo-fade", daemon=True)
    blinker.start()
    try:
        for grey, full in video:
            flat = grey.ravel()
            light = [float(LIGHT[flat[t]].mean()) for t in tiles]
            no_lamp = [min(a, b) for a, b in zip(no_lamp, light)]
            if len(dark) < DARK_FRAMES or sum(light) < dark[-1][0]:
                dark = sorted([*dark, (sum(light), full())], key=lambda d: d[0])[:DARK_FRAMES]
            if all(got > off and got - off >= LIT * (on - off) for got, off, on in zip(light, no_lamp, full_lamp)) \
                    and all(float((flat[t] >= WHITE).mean()) <= most for t, most in zip(tiles, may_stay)) \
                    and (last is None or not np.array_equal(grey, last)):  # a camera repeats a frame now and then
                frames.append(full())
                total, last = total + flat.astype(np.float32), grey
            if len(frames) >= want or clock() >= stop or done.is_set():
                break
    finally:
        done.set()
        blinker.join(10)
    if fault:
        raise fault[0]
    if len(frames) < MIN_FRAMES:
        raise NotCaught(f"only {len(frames)} frames were caught as the lamp faded and {MIN_FRAMES} are needed: try again")
    after = float((total / len(frames) >= WHITE)[every].mean())
    log.info("catch: %d frames, glare %.3f to %.3f", len(frames), before, after)
    return Caught(frames, [picture for _light, picture in dark], before, after)
