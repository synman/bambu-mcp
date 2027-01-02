"""calibration/bed_fit.py: how far the lens fit in camera/plate_view.py misses the plate's edges, and a refit.

Reads picture files taken before; talks to no printer, server or network. Only --check files give a result.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import math
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from camera import bed_area, plate_view  # noqa: E402

logger = logging.getLogger("bambu_mcp." + __name__)

EDGES = ("front", "right", "back", "left")
POINTS = 40             # points per edge, spread over the part of it in the picture
SPAN = 60               # profile samples each side of the drawn edge, one per pixel
SMOOTH = 5              # the profile is smoothed by a mean of this many samples
BORDER_PX = 60.0        # a point this near the picture border is not used
MIN_POINTS = 15         # an edge with fewer kept points is not measured
STEP_RATIO = 6.0        # a steepest step must be over this many times the median step of its line
END_SAMPLES = 3         # a step this close to a line's end is dropped
TANGENT_MM = 0.5        # the plate is walked this far each way to find an edge's direction in the picture
CUT_PX = 10.0           # a miss is cut off at this many pixels in the fit
MAX_ROUNDS = 40
# The least fall in the root mean square miss, in px, for a refit to be taken. A smaller fall is under what the
# measure can tell apart from its own rounding and noise, which is 0.24 to 0.27 px on the drawn pictures.
MIN_GAIN_PX = 0.25
READ_BACK_PX = 1.0      # the planted move must read back within this
MAX_ASPECT_DIFF = 0.01  # a picture of another size is scaled when its shape matches within this
PARAMS = 11             # rv (3), t (3), f, k1, k2, cx, cy
SIDE = np.arange(-SPAN, SPAN + 1, dtype=float)
PLANT_REASON = ("a planted 5 px shift does not read back within 1 px on every edge it is measured on, "
                "so the measure is not trusted on this picture")


@dataclasses.dataclass(frozen=True)
class EdgeMiss:
    points: int
    miss_px: float      # median size of the point misses
    shift_px: float     # median signed miss; moves the outline for the overlap


@dataclasses.dataclass(frozen=True)
class Miss:
    height: float
    edges: dict[str, EdgeMiss | None]
    miss_px: float | None
    overlap: float | None   # shared over joined area, as a fraction; None when no edge is measured


@dataclasses.dataclass(frozen=True)
class _Hits:
    """The kept points of one edge: plate position, drawn pixel, outward pixel normal and signed miss."""
    height: float
    x: np.ndarray
    y: np.ndarray
    u: np.ndarray
    v: np.ndarray
    nu: np.ndarray
    nv: np.ndarray
    miss: np.ndarray


class _Refused(Exception): """A command-line input this tool will not run on."""


def _project(view: plate_view.View, xs, ys, height: float) -> tuple[np.ndarray, np.ndarray]:
    pts = np.array([view.project(float(x), float(y), 0.0, height) for x, y in zip(xs, ys)], float).reshape(-1, 2)
    return pts[:, 0], pts[:, 1]


def _bilinear(gray: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    rows, cols = gray.shape
    u, v = np.clip(u, 0.0, cols - 1.000001), np.clip(v, 0.0, rows - 1.000001)
    u0, v0 = np.floor(u).astype(int), np.floor(v).astype(int)
    fu, fv = u - u0, v - v0
    top = gray[v0, u0] * (1 - fu) + gray[v0, u0 + 1] * fu
    bot = gray[v0 + 1, u0] * (1 - fu) + gray[v0 + 1, u0 + 1] * fu
    return top * (1 - fv) + bot * fv


def _locate(prof: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per profile: the signed position of its steepest step, and whether that step counts."""
    pad = np.pad(prof, ((0, 0), (SMOOTH // 2, SMOOTH // 2)), mode="edge")
    smooth = sum(pad[:, i:i + prof.shape[1]] for i in range(SMOOTH)) / SMOOTH
    ad = np.abs(np.diff(smooth, axis=1))
    k = np.argmax(ad, axis=1)
    med = np.median(ad, axis=1)
    rows = np.arange(len(k))
    raw = np.abs(np.diff(prof, axis=1))
    window = np.clip(k[:, None] + np.arange(-2, SMOOTH + 1)[None, :], 0, ad.shape[1] - 1)
    kr = window[rows, np.argmax(raw[rows[:, None], window], axis=1)]
    kc = np.clip(kr, 1, ad.shape[1] - 2)
    y0, y1, y2 = raw[rows, kc - 1], raw[rows, kc], raw[rows, kc + 1]
    den = y0 - 2 * y1 + y2
    curved = np.abs(den) > 1e-12
    off = np.where(curved, 0.5 * (y0 - y2) / np.where(curved, den, 1.0), 0.0)
    pos = kr + 0.5 + np.clip(off, -0.5, 0.5) - SPAN
    keep = (ad[rows, k] > STEP_RATIO * med) & (kr >= END_SAMPLES) & (kr <= ad.shape[1] - 1 - END_SAMPLES)
    return pos, keep


def _measure(gray: np.ndarray, view: plate_view.View, plate: tuple[float, float],
             height: float) -> dict[str, _Hits | None]:
    """The kept points of each edge; None where an edge is not measured."""
    width, depth = plate
    rows, cols = gray.shape
    corners = ((0.0, 0.0), (width, 0.0), (width, depth), (0.0, depth))
    ts = np.linspace(0.0, 1.0, 401)
    found: dict[str, _Hits | None] = {}
    for i, name in enumerate(EDGES):
        (ax, ay), (bx, by) = corners[i], corners[(i + 1) % 4]
        length = math.hypot(bx - ax, by - ay)
        xs, ys = ax + (bx - ax) * ts, ay + (by - ay) * ts
        us, vs = _project(view, xs, ys, height)
        ok = (BORDER_PX <= us) & (us <= cols - BORDER_PX) & (BORDER_PX <= vs) & (vs <= rows - BORDER_PX)
        if view.hides:
            ok &= np.array([not any(plate_view._inside(u, v, r) for r in view.hides) for u, v in zip(us, vs)])
        idx = np.flatnonzero(ok)
        if idx.size == 0:
            found[name] = None
            continue
        pick = idx[np.unique(np.round(np.linspace(0, idx.size - 1, POINTS)).astype(int))]
        x, y, u, v = xs[pick], ys[pick], us[pick], vs[pick]
        ex, ey = (bx - ax) / length * TANGENT_MM, (by - ay) / length * TANGENT_MM
        tp, tm = _project(view, x + ex, y + ey, height), _project(view, x - ex, y - ey, height)
        nu, nv = -(tp[1] - tm[1]), tp[0] - tm[0]   # outward for a camera above the plate, as every fit is
        norm = np.hypot(nu, nv)
        nu, nv = nu / norm, nv / norm
        pos, keep = _locate(_bilinear(gray, u[:, None] + SIDE * nu[:, None], v[:, None] + SIDE * nv[:, None]))
        if keep.sum() < MIN_POINTS:
            found[name] = None
            continue
        found[name] = _Hits(height, x[keep], y[keep], u[keep], v[keep], nu[keep], nv[keep], pos[keep])
    return found


def _fill(poly: np.ndarray, gu: np.ndarray, gv: np.ndarray) -> np.ndarray:
    """True on the grid pixels inside a polygon (even-odd rule)."""
    inside = np.zeros(gu.shape, bool)
    for i in range(len(poly)):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % len(poly)]
        with np.errstate(divide="ignore", invalid="ignore"):
            cross = (y0 > gv) != (y1 > gv)
            xint = x0 + (gv - y0) * (x1 - x0) / (y1 - y0)
        inside ^= cross & (gu < xint)
    return inside


def _overlap(view: plate_view.View, plate: tuple[float, float], height: float,
             edges: dict[str, EdgeMiss | None]) -> float:
    """Shared over joined area, in the picture, of the drawn outline and the outline with each measured edge moved."""
    width, depth = plate
    drawn = np.array([view.project(x, y, 0.0, height) for x, y in
                      ((0.0, 0.0), (width, 0.0), (width, depth), (0.0, depth))], float)
    lines = []
    for i, name in enumerate(EDGES):
        p, d = drawn[i], drawn[(i + 1) % 4] - drawn[i]
        n = np.array([-d[1], d[0]]) / math.hypot(d[0], d[1])   # outward for a camera above the plate
        lines.append((p + (0.0 if edges[name] is None else edges[name].shift_px) * n, d))
    moved = []
    for k in range(4):
        (a1, d1), (a2, d2) = lines[k - 1], lines[k]
        moved.append(a1 + np.linalg.solve(np.c_[d1, -d2], a2 - a1)[0] * d1)
    moved = np.array(moved)
    both = np.vstack([drawn, moved])
    cols, rows = view.picture
    c0, c1 = max(int(np.floor(both[:, 0].min())), 0), min(int(np.ceil(both[:, 0].max())) + 1, cols)
    r0, r1 = max(int(np.floor(both[:, 1].min())), 0), min(int(np.ceil(both[:, 1].max())) + 1, rows)
    gv, gu = np.mgrid[r0:r1, c0:c1].astype(float)
    a, b = _fill(drawn, gu, gv), _fill(moved, gu, gv)
    union = np.count_nonzero(a | b)
    return float(np.count_nonzero(a & b) / union) if union else 0.0


def edge_miss(gray: np.ndarray, view: plate_view.View, plate: tuple[float, float], height: float) -> Miss:
    """How far the lens fit's drawn plate edges are from the real ones in one picture."""
    hits = _measure(gray, view, plate, height)
    edges = {name: None if h is None else EdgeMiss(
        points=int(h.miss.size), miss_px=float(np.median(np.abs(h.miss))), shift_px=float(np.median(h.miss)))
        for name, h in hits.items()}
    used = np.concatenate([np.abs(h.miss) for h in hits.values() if h is not None] or [np.empty(0)])
    if used.size == 0:
        return Miss(float(height), edges, None, None)
    return Miss(float(height), edges, float(np.median(used)), _overlap(view, plate, height, edges))


def _shift_picture(gray: np.ndarray, du: float, dv: float) -> np.ndarray:
    """The picture moved by whole pixels, its edge filled by repeating the border."""
    du, dv = int(round(du)), int(round(dv))
    rows, cols = gray.shape
    pad = np.pad(gray, ((abs(dv), abs(dv)), (abs(du), abs(du))), mode="edge")
    return pad[abs(dv) - dv:abs(dv) - dv + rows, abs(du) - du:abs(du) - du + cols]


def planted_shift_ok(gray: np.ndarray, view: plate_view.View, plate: tuple[float, float], height: float,
                     shift: float = 5.0) -> bool:
    """True when a move right, then down, by shift px reads back within 1 px on every edge measured before it."""
    base = _measure(gray, view, plate, height)
    seen = 0
    for move in ((shift, 0.0), (0.0, shift)):
        after = _measure(_shift_picture(gray, *move), view, plate, height)
        for name in EDGES:
            hb = base[name]
            if hb is None:
                continue
            seen += 1
            expected = float(np.median(move[0] * hb.nu + move[1] * hb.nv))
            ha = after[name]
            if ha is None or abs(float(np.median(ha.miss)) - float(np.median(hb.miss)) - expected) > READ_BACK_PX:
                return False
    return seen > 0


def _pack(view: plate_view.View) -> np.ndarray:
    return np.array([*view.rv, *view.t, view.f, view.k1, view.k2, view.cx, view.cy], float)


def _unpack(view: plate_view.View, p: np.ndarray) -> plate_view.View:
    return dataclasses.replace(view, rv=tuple(map(float, p[0:3])), t=tuple(map(float, p[3:6])), f=float(p[6]),
                               k1=float(p[7]), k2=float(p[8]), cx=float(p[9]), cy=float(p[10]))


def _residuals(p: np.ndarray, start: plate_view.View, data) -> np.ndarray:
    x, y, h, ru, rv, nu, nv = data
    view = _unpack(start, p)
    proj = np.array([view.project(float(a), float(b), 0.0, float(c)) for a, b, c in zip(x, y, h)], float)
    return np.clip((ru - proj[:, 0]) * nu + (rv - proj[:, 1]) * nv, -CUT_PX, CUT_PX)


def _rms(r: np.ndarray) -> float:
    return float(np.sqrt(np.mean(r * r)))


def _jacobian(p: np.ndarray, r: np.ndarray, start: plate_view.View, data) -> np.ndarray:
    cols = []
    for j in range(PARAMS):
        step = 1e-6 * max(1.0, abs(p[j]))
        q = p.copy()
        q[j] += step
        cols.append((_residuals(q, start, data) - r) / step)
    return np.column_stack(cols)


def _collect(frames: list[tuple[np.ndarray, float]], view: plate_view.View, plate: tuple[float, float]):
    """The points of every edge measured in the frames, from the view, as the fit's data; None when there are none."""
    hits = [h for gray, height in frames for h in _measure(gray, view, plate, height).values() if h is not None]
    if not hits:
        return None
    return (
        np.concatenate([h.x for h in hits]), np.concatenate([h.y for h in hits]),
        np.concatenate([np.full(h.x.size, h.height) for h in hits]),
        np.concatenate([h.u + h.miss * h.nu for h in hits]), np.concatenate([h.v + h.miss * h.nv for h in hits]),
        np.concatenate([h.nu for h in hits]), np.concatenate([h.nv for h in hits]),
    )


def refine(frames: list[tuple[np.ndarray, float]], view: plate_view.View,
           plate: tuple[float, float]) -> plate_view.View:
    """The lens terms that make the squared misses least over the frames, or the old view when the gain is too small."""
    data = _collect(frames, view, plate)
    if data is None:
        return view
    p = _pack(view)
    r = _residuals(p, view, data)
    r0 = r
    cost = float(r @ r)
    lam = 1e-3
    for _ in range(MAX_ROUNDS):
        jac = _jacobian(p, r, view, data)
        a, g = jac.T @ jac, jac.T @ r
        try:
            dp = np.linalg.solve(a + lam * np.diag(np.maximum(np.diag(a), 1e-12)), -g)
        except np.linalg.LinAlgError as exc:
            logger.warning("refine: singular step, stopping: %s", exc)
            break
        r_try = _residuals(p + dp, view, data)
        cost_try = float(r_try @ r_try)
        if cost_try >= cost:
            lam *= 4
            if lam > 1e8:
                break
            continue
        p, r, cost, lam = p + dp, r_try, cost_try, max(lam / 4, 1e-9)
    return _unpack(view, p) if _rms(r0) - _rms(r) >= MIN_GAIN_PX else view


def _spec(text: str) -> tuple[Path, float]:
    path, _, height = text.rpartition("@")
    try:
        return Path(path), float(height)
    except ValueError as exc:
        raise _Refused(f"{text!r} has no bed height in mm after @") from exc


def _picture(path: Path, view: plate_view.View) -> np.ndarray:
    try:
        with Image.open(path) as im:
            gray = im.convert("L")
    except OSError as exc:
        raise _Refused(f"cannot read picture {path}: {exc}") from exc
    w, h = gray.size
    vw, vh = view.picture
    if abs((w / h) / (vw / vh) - 1.0) > MAX_ASPECT_DIFF:
        raise _Refused(f"picture {path} is {w}x{h}, another shape from the fit's {vw}x{vh}")
    if (w, h) != (vw, vh):
        gray = gray.resize((vw, vh), Image.BILINEAR)
    return np.asarray(gray, dtype=float)


def _row(label: str, m: Miss) -> str:
    edges = "  ".join(f"{n} " + ("not measured" if m.edges[n] is None else f"{m.edges[n].shift_px:+.2f}")
                      for n in EDGES)
    if m.miss_px is None:
        return f"{label}  {edges}  picture not measured"
    return f"{label}  {edges}  picture {m.miss_px:.2f} px  overlap {100 * m.overlap:.2f}%"


def _terms(v: plate_view.View) -> dict:
    return {"rv": tuple(v.rv), "t": tuple(v.t), "f": v.f, "k1": v.k1, "k2": v.k2, "cx": v.cx, "cy": v.cy}


def _run(args: argparse.Namespace) -> int:
    view = plate_view.view(args.model)
    if view is None or args.model not in bed_area.PLATES:
        raise _Refused(f"no lens fit and plate size for model {args.model!r}")
    plate = bed_area.PLATES[args.model][:2]
    fit, check = [_spec(s) for s in args.fit], [_spec(s) for s in args.check]
    both = {p for p, _ in fit} & {p for p, _ in check}
    if both:
        raise _Refused("in both --fit and --check: " + ", ".join(sorted(map(str, both))))
    withheld, fit_frames = False, []
    for path, height in fit:
        gray = _picture(path, view)
        if planted_shift_ok(gray, view, plate, height):
            fit_frames.append((gray, height))
        else:
            withheld = True
            print(f"{path} @{height:g}: left out of the fit, {PLANT_REASON}.")
    refined = refine(fit_frames, view, plate) if fit_frames else None
    records = []
    for path, height in check:
        gray = _picture(path, view)
        label = f"{path} @{height:g}"
        if not planted_shift_ok(gray, view, plate, height):
            withheld = True
            print(f"{label}: no result, {PLANT_REASON}.")
            records.append({"file": str(path), "height": height, "result": None})
            continue
        before = edge_miss(gray, view, plate, height)
        after = None if refined is None else edge_miss(gray, refined, plate, height)
        print(_row(f"{label} before", before))
        if after is not None:
            print(_row(f"{label} after ", after))
        records.append({"file": str(path), "height": height, "before": dataclasses.asdict(before),
                        "after": None if after is None else dataclasses.asdict(after)})
    if fit and refined is None:
        print("no fit picture passed the planted-shift check, so there is no refit")
    elif refined is not None and refined != view:
        print("refined lens terms for camera/plate_view.py:")
        print("\n".join(f"  {key} = {value!r}" for key, value in _terms(refined).items()))
    elif fit:
        print("the fit does not improve on the current lens terms, so they stand")
    if args.json:
        payload = {"model": args.model, "refined": None if refined is None else _terms(refined), "checks": records}
        Path(args.json).write_text(json.dumps(payload, indent=2))
    return 1 if withheld else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Measure the lens fit's plate edges on pictures, and refit it.")
    p.add_argument("--model", required=True)
    p.add_argument("--fit", nargs="*", default=[], metavar="FILE@MM", help="pictures the fit is refined from")
    p.add_argument("--check", nargs="+", required=True, metavar="FILE@MM", help="pictures that give the result")
    p.add_argument("--json", metavar="OUT.json")
    try:
        return _run(p.parse_args(argv))
    except _Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
