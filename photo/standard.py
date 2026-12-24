"""The photo standard. It knows pixels and printed lines, never a camera or a phone.

Every measurement is taken at one scale, LINE_PX pixels per printed line, after the tile is squared up
from its four corners. So a phone, a macro lens and a printer's own camera are judged by the same rules.

The limits come from 47 tiles in five phone photos (black matte PLA, white ABS) and an H2D chamber
camera series, all with known labels. Each photo was shrunk and blurred in steps to see where the
order of the tiles broke:
  size       the best tiles stayed first from 13 px per line down to 2, and were lost near 1. FULL_LINE_PX keeps a margin of 2.
  sharpness  the best tiles stayed first to a blur of 0.15 of a line and were lost by 0.4. By then texture at the
             line pitch is under SOFT of the coarser texture on the roughest tile. In between, contrast fails first.
  contrast   on dark filament the seams go black and the pick matched the fingertip. On white they dip a few
             percent, about what the lamp's own fall-off does, so white only narrows the choice.
  glare      a tile with more than MAX_CLIP of its pixels blown out scored rough for that reason alone.
"""

from __future__ import annotations

import logging

import numpy as np
from PIL import Image, ImageDraw

log = logging.getLogger("bambu_mcp." + __name__)

FACE_MM = (40.0, 20.0)  # Studio's tile face. The digit tab sticks out 10 mm from the middle of one long side
LINE_PER_NOZZLE = 1.05  # top line width over nozzle diameter, about 0.42 mm on a 0.4 nozzle
LINE_PX = 8            # pixels per printed line after squaring up
INNER = 0.5            # share of each side that is scored: edges and tabs show other faults
TRIM = 0.15            # cut from each side of the scored part after flattening, where the blur leaves halos

FULL_LINE_PX = 4.0     # pixels per printed line in the photo, along the tile's shorter side
MIN_LINE_PX = 1.0
MAX_CLIP = 0.02        # share of pixels at or near pure white
CLIPPED = 250
TOO_DARK = 0.005       # linear light: below it an 8-bit photo has only a few steps left to show a seam
SHEEN_RATIO = 3.0      # brightest tile over darkest
SOFT = 0.3
DARK_WORKS = 0.10       # share of dark seam some tile must show before dark share can rank tiles
CLOSED_DARK = 0.10      # most dark seam a closed tile shows: closed tiles read 0.02 to 0.05, open ones 0.19 and up
TREND = 0.7             # rank correlation of score with flow, over at least TREND_TILES tiles, before a photo may say which way to go
TREND_TILES = 5
MAX_TILT = 2.0         # pixels per mm on the better seen side over the other
# share of the light on the tiles that is not the lamp the photo is judged by; over it the scores run high
AMBIENT_MAX = 0.25
# white tiles read 2 to 3 times rougher in daylight, so under other light a tile must stand this much further out
AMBIENT_INFLATES = 3.0


def to_linear(srgb):
    return np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)


def blur(y, sigma):
    r = max(1, int(3 * sigma))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    p = np.pad(y, r, mode="reflect")
    p = np.apply_along_axis(lambda v: np.convolve(v, k, "valid"), 0, p)
    return np.apply_along_axis(lambda v: np.convolve(v, k, "valid"), 1, p)


def corners(label, box, size):
    """Four (x, y) corners from [x0, y0, x1, y1] or four [x, y] points, in order around the face."""
    try:
        flat = [float(v) for v in box] if len(box) == 4 and not hasattr(box[0], "__len__") else None
        pts = ([(flat[0], flat[1]), (flat[2], flat[1]), (flat[2], flat[3]), (flat[0], flat[3])] if flat
               else [(float(x), float(y)) for x, y in box])
    except (TypeError, ValueError) as exc:
        log.debug("tile corners could not be parsed: %s", type(exc).__name__)
        pts = []
    if len(pts) != 4:
        raise ValueError(f"tile {label}: give [left, top, right, bottom] or four [x, y] corners, got {box}")
    if not all(0 <= x <= size[0] and 0 <= y <= size[1] for x, y in pts):
        raise ValueError(f"tile {label}: {box} is not inside the {size[0]}x{size[1]} photo")
    turns = []
    for i in range(4):
        (ax, ay), (bx, by), (cx, cy) = pts[i], pts[(i + 1) % 4], pts[(i + 2) % 4]
        turns.append((bx - ax) * (cy - by) - (by - ay) * (cx - bx))
    if not (all(t > 0 for t in turns) or all(t < 0 for t in turns)):
        raise ValueError(f"tile {label}: the corners do not go around the face in order")
    return pts


def sides(quad):
    q = np.asarray(quad, float)
    e = [float(np.linalg.norm(q[i] - q[(i + 1) % 4])) for i in range(4)]
    return (e[0] + e[2]) / 2, (e[1] + e[3]) / 2


def lay_flat(quad):
    """(the corners turned so the first side is a long one, pixels per mm along the face, across it)."""
    a, b = sides(quad)
    if a < b:
        quad, a, b = [*quad[1:], quad[0]], b, a
    return quad, a / FACE_MM[0], b / FACE_MM[1]


def square_up(img, quad, size, inner=1.0):
    c = np.mean(quad, axis=0)
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = [tuple(c + (np.asarray(p) - c) * inner) for p in quad]
    return img.transform(size, Image.QUAD, (x0, y0, x3, y3, x2, y2, x1, y1), Image.BICUBIC)


def _sharpness(flat):
    """Texture at the line pitch over coarser texture, both above the noise. None when there is no texture."""
    f = np.abs(np.fft.fft2((flat - flat.mean()) * np.outer(*(np.hanning(n) for n in flat.shape)))) ** 2
    down, across = (np.fft.fftfreq(n) * LINE_PX for n in flat.shape)  # cycles per printed line
    r = np.hypot(*np.meshgrid(across, down))
    noise = f[(r > 2.8) & (r <= 3.6)].mean()
    line, coarse = f[(r > 0.6) & (r <= 1.4)].mean() - noise, f[(r > 0.15) & (r <= 0.5)].mean() - noise
    if max(line, coarse) <= max(noise, 1e-12):
        return None
    return float(max(line, 0) / max(coarse, noise, 1e-12))  # perfectly even lines have no coarser texture


def ambient_share(dark, lit, quads=None) -> float:
    """Share of the light in `lit` that is still there in `dark`, the same view with the judged lamp off.

    An upper bound: a camera that brightens its picture when the lamp goes off makes the share look larger, never smaller.
    """
    if dark.size != lit.size:
        raise ValueError("the dark and the lit photo are not the same size")
    rgb_dark = np.asarray(dark.convert("RGB"), dtype=np.float64)
    rgb_lit = np.asarray(lit.convert("RGB"), dtype=np.float64)
    keep = (rgb_dark.max(axis=2) < CLIPPED) & (rgb_lit.max(axis=2) < CLIPPED)
    if quads is not None:
        inside = np.zeros(keep.shape, dtype=bool)
        for quad in (quads.values() if isinstance(quads, dict) else quads):
            mask = Image.new("L", lit.size, 0)
            ImageDraw.Draw(mask).polygon([tuple(p) for p in quad], fill=1)
            inside |= np.asarray(mask, dtype=bool)
        keep &= inside
    if not keep.any():
        return 1.0
    lum = np.array([0.2126, 0.7152, 0.0722])
    lit_light = (to_linear(rgb_lit[keep] / 255) @ lum)
    dark_light = (to_linear(rgb_dark[keep] / 255) @ lum)
    median_lit = float(np.median(lit_light))
    if median_lit <= 0:
        return 1.0
    return float(min(1.0, max(0.0, float(np.median(dark_light)) / median_lit)))


def measure(img, quad, line_mm):
    """One tile's numbers. `patch` is its squared-up centre in linear light."""
    quad, along, across = lay_flat(quad)
    size = tuple(round(LINE_PX * mm / line_mm * INNER) for mm in FACE_MM)
    rgb = np.asarray(square_up(img, quad, size, INNER), dtype=np.float64)
    patch = to_linear(rgb / 255) @ np.array([0.2126, 0.7152, 0.0722])
    median = float(np.median(patch))
    out = {"patch": patch, "line_px": min(along, across) * line_mm, "tilt": max(along, across) / min(along, across), "median": median,
           "clipped": float((rgb.max(axis=2) >= CLIPPED).mean())}
    if median <= 0:
        return out | {"dark": 0.0, "rough": 0.0, "sharp": None, "noise": {"dark": 0.0, "rough": 0.0}}
    e = int(TRIM * size[1])
    flat = (patch / np.maximum(blur(patch, LINE_PX * 1.5), 1e-6) - 1)[e:-e, e:-e]
    dark = (patch < 0.5 * median)
    return out | {
        "dark": float(dark.mean()), "rough": float(flat.std()), "sharp": _sharpness(flat),
        "noise": {"dark": _spread(dark.astype(float), np.mean), "rough": _spread(flat, np.std)},
    }


def _spread(a, stat):
    """Half the range over the four quarters: how much the number moves within one tile."""
    y, x = a.shape[0] // 2, a.shape[1] // 2
    q = [float(stat(p)) for p in (a[:y, :x], a[:y, x:], a[y:, :x], a[y:, x:])]
    return (max(q) - min(q)) / 2


def tile_fault(m):
    """Why this tile cannot be scored, or ''."""
    if m["line_px"] < MIN_LINE_PX:
        return f"too small: {m['line_px']:.1f} pixels per printed line, needs {MIN_LINE_PX:g}"
    if m["clipped"] > MAX_CLIP:
        return f"glare: {m['clipped'] * 100:.0f}% of it is blown out, the limit is {MAX_CLIP * 100:g}%"
    if m["median"] < TOO_DARK:
        return "too dark to show a seam"
    return ""


def grade(tiles):
    """(level, checks). level is 'full', 'narrow' or 'refused'; checks says why, one line each.

    full     sharp, large and with enough contrast to name the most closed tile
    narrow   can find the clearly open tiles, and nothing finer
    refused  proves nothing
    """
    usable = {k: m for k, m in tiles.items() if not tile_fault(m)}
    if len(usable) < 2:
        return "refused", [{"check": "tiles", "ok": False, "detail": f"{len(usable)} of {len(tiles)} tiles can be scored, needs 2"}]
    size = min(m["line_px"] for m in usable.values())
    rough = max(usable.values(), key=lambda m: m["rough"])
    light = [m["median"] for m in usable.values()]
    tilt = max(m["tilt"] for m in usable.values())
    seams = max(m["dark"] for m in usable.values())
    bad = len(tiles) - len(usable)
    checks = [
        {"check": "size", "ok": size >= FULL_LINE_PX, "detail": f"{size:.1f} pixels per printed line, {FULL_LINE_PX:g} for a full read"},
        {"check": "sharpness", "ok": rough["sharp"] is not None and rough["sharp"] >= SOFT,
         "detail": f"line detail {rough['sharp'] or 0:.2f}, {SOFT:g} for a full read"},
        {"check": "contrast", "ok": seams >= DARK_WORKS,
         "detail": f"dark seams cover {seams * 100:.0f}% of the most open tile, {DARK_WORKS * 100:g}% for a full read"},
        {"check": "glare and dark", "ok": not bad, "detail": f"{bad} of {len(tiles)} tiles left out"},
        {"check": "even light", "ok": max(light) / min(light) <= SHEEN_RATIO,
         "detail": f"brightest tile is {max(light) / min(light):.1f} times the darkest, best under {SHEEN_RATIO:g}"},
        {"check": "tilt", "ok": tilt <= MAX_TILT, "detail": f"one side is seen {tilt:.1f} times as large as the other, best under {MAX_TILT:g}"},
    ]
    return ("full" if all(c["ok"] for c in checks[:3]) else "narrow"), checks
