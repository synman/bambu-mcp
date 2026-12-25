"""Take the lamps out of tile scores: many photos of one plate, at other bed heights, lamps or layouts.

A raw score follows where a tile sits under the lamps more than how it printed. Here each photo gets its own smooth
surface over the plate, which is the light, and each tile gets one number shared by every photo, which is the tile.
"""

from __future__ import annotations

import itertools
import math

import numpy as np

from photo import standard as std

PX_MM = 8               # pixels per mm after squaring up
PATCH_MM = 5.0
RIM_MM = (2.0, 3.0)     # kept clear at each end and each side of the face: the edge ridge is not the top skin
WHITE = 245             # a pixel this bright, or next to one, is glare and is not read
MIN_CLEAR = 0.5         # share of a patch that must be readable
MIN_PATCHES = 4         # per tile and photo
MIN_PHOTOS = 2          # photos that must read a tile before it gets a score
SAME = 1e-9             # a direction this much weaker than the strongest one is not measured at all
LOOSE = 1e-6            # and an offset with more than this much of such a direction in it is not fixed by the patches
SURFACES = (1, 2, 3)    # degrees of the light surface tried: the one whose tile halves read most alike gives the score
MIN_GAP = 2.0           # two scores closer than this many times are a tie, even when the halves test reads better


def patches(img, face_px, face_mm):
    """[(x, y, right half, far half, log roughness)] for the readable PATCH_MM squares of one face.

    face_px and face_mm are the same four corners in the same order, in the photo and on the plate.
    """
    (x0, y0), (x1, y1) = face_mm[0], face_mm[2]
    w, h = round(abs(x1 - x0) * PX_MM), round(abs(y1 - y0) * PX_MM)
    rgb = np.asarray(std.square_up(img, face_px, (w, h)), dtype=np.float64)
    light = std.to_linear(rgb / 255) @ np.array([0.2126, 0.7152, 0.0722])
    clear = (std.blur((rgb.max(axis=2) >= WHITE).astype(float), PX_MM * 0.4) <= 0.02).astype(float)
    ends, rims = (round(mm * PX_MM) for mm in RIM_MM)
    clear[:rims] = clear[-rims:] = 0
    clear[:, :ends] = clear[:, -ends:] = 0
    around = std.blur(light * clear, PX_MM) / np.maximum(std.blur(clear, PX_MM), 1e-3)
    flat = light / np.maximum(around, 1e-6) - 1
    step, out = round(PATCH_MM * PX_MM), []
    for top, left in itertools.product(range(0, h - step + 1, step), range(0, w - step + 1, step)):
        at = np.s_[top:top + step, left:left + step]
        ok = clear[at] > 0
        if ok.mean() <= MIN_CLEAR or np.median(light[at][ok]) < std.TOO_DARK:
            continue
        rough = float(flat[at][ok].std())
        if rough > 0:
            u, v = (left + step / 2) / w, (top + step / 2) / h
            out.append((x0 + u * (x1 - x0), y0 + v * (y1 - y0), u > 0.5, v > 0.5, float(np.log(rough))))
    return out


def _fit(x, y, value, photo, group, degree):
    """One offset per group, their mean 0, with a light surface of this degree per photo taken out.

    None when the patches do not fix the offsets: some light surface could then stand in for a difference between groups.
    """
    x, y = ((v - v.mean()) / (np.ptp(v) / 2 or 1) for v in (x, y))
    terms = np.stack([x ** a * y ** b for a in range(degree + 1) for b in range(degree + 1 - a)], axis=1)
    photos, groups, n = photo.max() + 1, group.max() + 1, terms.shape[1]
    rows = np.zeros((len(value) + 1, n * photos + groups))
    for i in range(photos):
        rows[:-1][photo == i, i * n:(i + 1) * n] = terms[photo == i]
    rows[np.arange(len(value)), n * photos + group] = 1
    rows[-1, n * photos:] = 100
    left, size, right = np.linalg.svd(rows, full_matrices=False)
    used = size > size[0] * SAME
    if np.abs(right[~used][:, n * photos:]).max(initial=0) > LOOSE or rows.shape[0] < rows.shape[1]:
        return None
    return (right[used].T @ (left[:, used].T @ np.append(value, 0) / size[used]))[n * photos:]


def _groups(pairs):
    """The tiles that photos link to each other, as sets. pairs is {(photo, tile)}: tiles in one photo are linked."""
    groups = []
    for photo in {i for i, _ in pairs}:
        seen = {k for i, k in pairs if i == photo}
        joined = [g for g in groups if g & seen]
        groups = [g for g in groups if not g & seen] + [seen.union(*joined)]
    return groups


def _readable(shots):
    """{(photo, tile)} that can carry a comparison: a tile read in MIN_PHOTOS photos, each with another such tile in it."""
    pairs = {(i, k) for i, shot in enumerate(shots) for k, found in shot.items() if len(found) >= MIN_PATCHES}
    while True:
        photos, tiles = ([pair[side] for pair in pairs] for side in (0, 1))
        kept = {(i, k) for i, k in pairs if photos.count(i) > 1 and tiles.count(k) >= MIN_PHOTOS}
        if kept == pairs:
            return pairs
        pairs = kept


def solve(shots):
    """Scores with the light taken out, from [{label: patches}] with one entry per photo.

    1 is the average tile and lower is smoother. "low" and "high" span every surface degree with every photo left out
    in turn, when there are 3 or more and the rest still link every tile. "halves" is the method's own error: each tile is cut in two, the halves are one print, and this is how many
    times apart the worst pair still reads. Two scores under "gap" times apart are a tie. "left_out" is {tile: photos that
    read it}: under MIN_PHOTOS, or with no other tile beside it to be compared with.
    """
    pairs = _readable(shots)
    counts = {k: sum(tile == k for _, tile in pairs) for shot in shots for k in shot}
    labels = sorted((k for k, n in counts.items() if n), key=float)
    if len(labels) < 2:
        raise ValueError(f"under 2 tiles could be read together in {MIN_PHOTOS} photos: clear the glare or take photos at other bed heights")
    if len(groups := _groups(pairs)) > 1:
        sides = " and ".join(sorted(", ".join(sorted(g, key=float)) for g in groups))
        raise ValueError(f"no photo reads tiles of both groups, {sides}, so they cannot be compared: add a photo that shows both")
    data = np.array([(*patch, i, labels.index(k)) for i, shot in enumerate(shots) for k in labels
                     if (i, k) in pairs for patch in shot[k]], dtype=float)
    x, y, value = data[:, 0], data[:, 1], data[:, 4]
    photo, group = np.unique(data[:, 5], return_inverse=True)[1], data[:, 6].astype(int)

    def offsets(use, degree):
        if _groups(set(zip(photo[use], group[use]))) != [set(range(len(labels)))]:
            return None  # without that photo some tile is gone, or nothing links it to the rest
        found = _fit(x[use], y[use], value[use], np.unique(photo[use], return_inverse=True)[1], group[use], degree)
        return None if found is None else np.exp(found)

    whole = np.ones(len(data), bool)
    full = [offsets(whole, d) for d in SURFACES]
    parts = [whole] + ([photo != i for i in range(photo.max() + 1)] if photo.max() > 1 else [])
    spread = np.array([o for use in parts for d in SURFACES if (o := offsets(use, d)) is not None])
    apart = []
    for degree in SURFACES:
        worst = [np.abs(np.diff(halves.reshape(-1, 2), axis=1)).max()
                 for half in (data[:, 2], data[:, 3]) if len(set(both := group * 2 + half.astype(int))) == 2 * len(labels)
                 and (halves := _fit(x, y, value, photo, both, degree)) is not None]
        apart.append(float(np.exp(max(worst))) if worst and full[SURFACES.index(degree)] is not None else math.inf)
    if min(apart) == math.inf:
        raise ValueError("no tile could be read on both of its halves, so the light cannot be told from the tiles: clear the glare")
    best = int(np.argmin(apart))
    return {"scores": {k: {"score": float(full[best][i]), "low": float(spread[:, i].min()), "high": float(spread[:, i].max()),
                           "photos": counts[k]} for i, k in enumerate(labels)},
            "left_out": {k: len([s for s in shots if len(s.get(k, ())) >= MIN_PATCHES]) for k in sorted(set(counts) - set(labels), key=float)}, "gap": max(MIN_GAP, apart[best]), "halves": apart[best]}


def first_break(scores, gap):
    """(last clean label, first rough label, whether every faster tile is rougher too) going up in speed, or Nones."""
    labels = sorted(scores, key=float)
    for i in range(1, len(labels)):
        slower = max(scores[k]["score"] for k in labels[:i])
        if scores[labels[i]]["score"] >= gap * slower:
            return labels[i - 1], labels[i], all(scores[k]["score"] > slower for k in labels[i:])
    return None, None, None
