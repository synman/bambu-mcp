"""The shape of a speed test tile: the slicer's own flow tile, 40 x 20 mm with a tab, its speed cut under the tab."""

from __future__ import annotations

import itertools

FACE_W, FACE_D, TAB_X, TAB_D = 40.0, 20.0, (10.0, 30.0), 10.0
HEIGHT, CUT = 1.4, 0.4          # mm, before the project scales it to its layers
DIGIT_W, DIGIT_H, STROKE, NICK = 7.0, 8.0, 1.2, 0.5   # NICK keeps two strokes apart, so no two cuts touch
SPACE = 2.5                     # between digits: the decimal point sits in it
ROOM = 18.0                     # of the tab's 20 mm
PITCH = (42.0, 32.0)            # centre to centre in the block
ACROSS = 3
_STROKES = {"0": "abcdef", "1": "bc", "2": "abged", "3": "abgcd", "4": "fgbc", "5": "afgcd", "6": "afgedc", "7": "abc",
            "8": "abcdefg", "9": "abcdfg"}


def _cuts(label):
    """Rectangles (x0, y0, x1, y1) to cut under the tab, mirrored, since they are read from below."""
    digits = label.replace(".", "")
    wide = min(DIGIT_W, (ROOM - SPACE * (len(digits) - 1)) / len(digits))
    left = FACE_W / 2 - (len(digits) * (wide + SPACE) - SPACE) / 2
    base, half = FACE_D + (TAB_D - DIGIT_H) / 2, DIGIT_H / 2
    strokes = {"a": (STROKE + NICK, DIGIT_H - STROKE, wide - STROKE - NICK, DIGIT_H),
               "g": (STROKE + NICK, half - STROKE / 2, wide - STROKE - NICK, half + STROKE / 2),
               "d": (STROKE + NICK, 0, wide - STROKE - NICK, STROKE),
               "f": (0, half + NICK / 2, STROKE, DIGIT_H), "b": (wide - STROKE, half + NICK / 2, wide, DIGIT_H),
               "e": (0, 0, STROKE, half - NICK / 2), "c": (wide - STROKE, 0, wide, half - NICK / 2)}
    found, i = [], 0
    for ch in label:
        x = left + i * (wide + SPACE)
        if ch == ".":
            found.append((x - (SPACE + STROKE) / 2, 0, x - (SPACE - STROKE) / 2, STROKE))
        else:
            found += [(x + a, b, x + c, d) for a, b, c, d in (strokes[s] for s in _STROKES[ch])]
            i += 1
    return [(FACE_W - c, base + b, FACE_W - a, base + d) for a, b, c, d in found]


def mesh(label, place=0):
    """(the <mesh> text, its points) of one tile, `place` steps along a block three wide. Every edge joins two faces."""
    cuts = _cuts(label)
    xs = sorted({0.0, *TAB_X, FACE_W, *(round(v, 4) for c in cuts for v in (c[0], c[2]))})
    ys = sorted({0.0, FACE_D, FACE_D + TAB_D, *(round(v, 4) for c in cuts for v in (c[1], c[3]))})
    zs = [0.0, CUT, HEIGHT]
    shift = (place % ACROSS * PITCH[0], place // ACROSS * PITCH[1], 0.0)

    def filled(x, y, z):
        if y > FACE_D and not TAB_X[0] < x < TAB_X[1]:
            return False
        return not (z < CUT and any(a < x < c and b < y < d for a, b, c, d in cuts))

    return grid_mesh(xs, ys, zs, filled, shift)


def grid_mesh(xs, ys, zs, filled, shift=(0.0, 0.0, 0.0)):
    """(the <mesh> text, its points) of the cells between the lines xs, ys, zs whose middle filled(x, y, z) says is solid."""
    axes = (xs, ys, zs)

    def solid(cell):
        if not all(0 <= n < len(axis) - 1 for n, axis in zip(cell, axes)):
            return False
        return filled(*((axis[n] + axis[n + 1]) / 2 for n, axis in zip(cell, axes)))

    ids, faces = {}, []
    for cell in itertools.product(*(range(len(axis) - 1) for axis in axes)):
        if not solid(cell):
            continue
        ends = [(axis[n], axis[n + 1]) for axis, n in zip(axes, cell)]
        for axis, side in itertools.product(range(3), (0, 1)):
            if solid(tuple(n + (2 * side - 1) * (a == axis) for a, n in enumerate(cell))):
                continue
            u, v = (axis + 1) % 3, (axis + 2) % 3
            ring = []
            for a, b in ((0, 0), (1, 0), (1, 1), (0, 1))[::1 if side else -1]:
                point = [0.0] * 3
                point[axis], point[u], point[v] = ends[axis][side], ends[u][a], ends[v][b]
                ring.append(ids.setdefault(tuple(round(p + s, 4) for p, s in zip(point, shift)), len(ids)))
            faces += [(ring[0], ring[1], ring[2]), (ring[0], ring[2], ring[3])]
    points = list(ids)
    text = ("<mesh><vertices>" + "".join('<vertex x="%g" y="%g" z="%g"/>' % p for p in points) + "</vertices><triangles>"
            + "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % f for f in faces) + "</triangles></mesh>")
    return text, points
