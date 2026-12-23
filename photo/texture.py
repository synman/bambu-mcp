"""Compare flow tiles across two or more photos by their print lines: how strong, and which way they lean.

The dark share in `tiles` needs seams that go black, so it cannot pick on light filament. This read measures the
line texture itself. One photo cannot tell a lamp's reflection from a ridge, so a call needs two photos that agree.

The limits come from one print set, white ABS from a 0.6 mm nozzle, in a handful of phone photos:
  PX_MM_MIN   about 10 pixels on a 0.65 mm line
  MAX_CLIP    a plainly glared tile read 0.084, clean ones under 0.011
  EDGE        a tile cut by the frame edge read 1.8 where it read 3.3 in the middle of another photo
  ROUGH       the same tile moved up to 1.8 times between photos, and a ridged one sat 2.7 times above the flattest
  SKEW        the ridged tile read +0.5 to +0.7
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from photo import standard as std
from photo.tiles import labels_ok

PXMM = 30          # every face is squared up to this many pixels per mm
INNER = 0.6        # share of each side that is read
PX_MM_MIN = 15.0
MAX_CLIP = 0.03
EDGE = 0.03        # share of the frame on each side
ROUGH = 2.0        # texture over the flattest usable tile in the same photo
SKEW = 0.4
PITCH_MM = (0.35, 1.2)  # where a line pitch is looked for
STRETCH = 0.15     # a close-up runs from this much darker than its surroundings to this much brighter
FLAT, OVER, UNDER, ROUGH_ONLY, NO_CALL = "flat", "ridges, over", "grooves, under", "rough, way unclear", "no call"


def _square_up(img, quad):
    """The whole face with its perspective removed. The scorer in `standard` maps corners bilinearly, which bends lines on a tilted tile."""
    w, h = (round(mm * PXMM) for mm in std.FACE_MM)
    rows, rhs = [], []
    for (u, v), (x, y) in zip([(0, 0), (w, 0), (w, h), (0, h)], quad):
        rows += [[u, v, 1, 0, 0, 0, -u * x, -v * x], [0, 0, 0, u, v, 1, -u * y, -v * y]]
        rhs += [x, y]
    return img.transform((w, h), Image.PERSPECTIVE, tuple(np.linalg.solve(np.array(rows, float), np.array(rhs, float))), Image.BICUBIC)


def measure(img, quad):
    """One tile's numbers. `flat` is its centre with the lamp's fall-off divided out."""
    quad, along, across = std.lay_flat(quad)
    rgb = np.asarray(_square_up(img, quad), dtype=np.float64)
    y = std.to_linear(rgb / 255) @ np.array([0.2126, 0.7152, 0.0722])
    my, mx = (round(n * (1 - INNER) / 2) for n in y.shape)
    part = np.s_[my:-my, mx:-mx]
    c = (y / np.maximum(std.blur(y, PXMM), 1e-6) - 1)[part]
    c = c - c.mean()
    power = np.abs(np.fft.fft2(c * np.outer(*(np.hanning(n) for n in c.shape)))) ** 2
    fy, fx = np.fft.fftfreq(c.shape[0])[:, None], np.fft.fftfreq(c.shape[1])[None, :]
    freq = np.hypot(fx, fy)
    band = (freq > 1 / (PITCH_MM[1] * PXMM)) & (freq < 1 / (PITCH_MM[0] * PXMM))
    row, col = np.unravel_index(np.argmax(np.where(band, power, 0)), power.shape)
    px, py = fx[0, col], fy[row, 0]
    peak = float(np.hypot(px, py))
    comb = np.zeros(power.shape, bool)
    for m in (-4, -3, -2, -1, 1, 2, 3, 4):
        comb |= np.hypot(fx - m * px, fy - m * py) < 0.15 * peak
    texture = freq > 1 / (4.0 * PXMM)
    share = float(power[comb & texture].sum() / max(power[texture].sum(), 1e-12))
    yy, xx = np.mgrid[0:c.shape[0], 0:c.shape[1]]
    t = (xx * px + yy * py) / peak
    bins = np.round(t - t.min()).astype(int).ravel()
    count = np.bincount(bins)
    keep = count > 0.3 * count.max()
    line = np.bincount(bins, c.ravel())[keep] / count[keep]
    line = line - line.mean()
    total = float(c.std()) * 100
    return {"flat": c, "lines": total * share ** 0.5, "rest": total * max(1 - share, 0) ** 0.5, "total": total, "share": share,
            "skew": float((line ** 3).mean() / max(line.std() ** 3, 1e-12)), "pitch_mm": 1 / peak / PXMM, "px_mm": (along + across) / 2,
            "clipped": float((rgb.max(axis=2) >= std.CLIPPED)[part].mean()), "median": float(np.median(y[part]))}


def fault(m, quad, size):
    """Why this tile cannot be used from this photo, or ''."""
    if m["px_mm"] < PX_MM_MIN:
        return f"too small: {m['px_mm']:.0f} pixels per mm, needs {PX_MM_MIN:g}"
    if m["clipped"] > MAX_CLIP:
        return f"glare: {m['clipped'] * 100:.0f}% of it is blown out, the limit is {MAX_CLIP * 100:g}%"
    if m["median"] < std.TOO_DARK:
        return "too dark to show a line"
    if any(not EDGE <= v / n <= 1 - EDGE for point in quad for v, n in zip(point, size)):
        return "at the edge of the frame"
    return ""


def call(shots):
    """{label: {"call", "times_flattest", "skew"}} from [{label: numbers with 'fault'}], one dict per photo."""
    times, skews = {}, {}
    for shot in shots:
        good = {k: m for k, m in shot.items() if not m["fault"]}
        if len(good) < 2:
            continue
        low = max(min(m["total"] for m in good.values()), 1e-6)
        for k, m in good.items():
            times.setdefault(k, []).append(m["total"] / low)
            skews.setdefault(k, []).append(m["skew"])
    out = {}
    for k in sorted({k for shot in shots for k in shot}, key=float):
        t, lean = times.get(k, []), float(np.mean(skews[k])) if k in skews else None
        if len(t) < 2:
            word, why = NO_CALL, f"usable in {len(t)} of {len(shots)} photos, needs 2"
        elif all(v < ROUGH for v in t):
            word, why = FLAT, ""
        elif all(v >= ROUGH for v in t):
            word, why = OVER if lean >= SKEW else UNDER if lean <= -SKEW else ROUGH_ONLY, ""
        else:
            word, why = NO_CALL, "the photos disagree"
        out[k] = {"call": word, "why": why, "times_flattest": [round(v, 1) for v in t], "skew": None if lean is None else round(lean, 2)}
    return out


def analyse(pictures):
    """[(image, {label: box})] to (result, shots, quads), the last two one dict per photo."""
    shots, quads = [], []
    for img, tiles in pictures:
        q = {k: std.corners(k, b, img.size) for k, b in labels_ok(tiles).items()}
        seen = {k: measure(img, v) for k, v in q.items()}
        for k, m in seen.items():
            m["fault"] = fault(m, q[k], img.size)
        shots.append(seen)
        quads.append(q)
    # "-5" and "-5.0" name one tile
    first = {}
    shots = [{first.setdefault(float(k), k): m for k, m in s.items()} for s in shots]
    quads = [{first[float(k)]: v for k, v in q.items()} for q in quads]
    calls = call(shots)
    warnings = []
    for i, s in enumerate(shots, 1):
        if any(m["share"] >= 0.5 and not 0.75 <= m["pitch_mm"] / np.median([n["pitch_mm"] for n in s.values()]) <= 1.33 for m in s.values()):
            warnings.append(f"photo {i}: the line pitch differs between tiles, so check that every box covers one whole face")
    flat = [k for k, c in calls.items() if c["call"] == FLAT]
    inside = [k for k, c in calls.items() if flat and c["call"] == NO_CALL and float(flat[0]) < float(k) < float(flat[-1])]
    if inside:
        warnings.append(f"tile {', '.join(inside)} sits between flat tiles and got no call")
    if not flat:
        warnings.append("no tile was found flat in two photos, so these photos pick nothing")
    warnings.append("this read cannot rank the flat tiles: a fingertip does")
    return {"calls": calls, "flat": flat, "warnings": warnings}, shots, quads


def close_up(m):
    """The read area as a picture. Every tile gets the same stretch, so two can be compared by eye."""
    return Image.fromarray((np.clip(m["flat"] / (2 * STRETCH) + 0.5, 0, 1) * 255).astype("uint8"))
