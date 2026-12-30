"""Check a designed part: render it with the PythonSCAD engine, measure the mesh, draw it, check it can be printed.

Every command prints one JSON object on stdout. A failure prints {"error": "<plain reason>"} and exits 1.
Run: python3 part_check.py COMMAND ... (see SKILL.md). Standard library, numpy and matplotlib only.
"""

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from collections import Counter
from pathlib import Path

try:
    import numpy as np
except ImportError as exc:
    print(json.dumps({"error": f"this Python cannot load numpy: {exc}. Use the Python that SKILL.md names as PY."}))
    raise SystemExit(1) from exc

DEFAULT_ENGINE = "~/.bambu-mcp/pythonscad/build/PythonSCAD.app/Contents/MacOS/PythonSCAD"
RENDER_TIMEOUT_S = 300
WELD_DECIMALS = 5            # points are rounded to 1e-5 mm before edges are matched
FLAT_TOL_MM = 0.01           # a triangle is flat on the lowest plane within this height
FLAT_BASE_MIN_MM2 = 20.0     # the flat base must have at least this area
OVERHANG_DEG = 45.0          # faces tilted more than this below the horizon are overhangs
OVERHANG_TOL = 1e-4          # slack on the normal's z, so a face at the limit itself passes after float rounding
SMALL_FACTOR = 2.0           # the smallest of size x and y is at least this many nozzles


def read_stl(path):
    """The triangles of a binary or ASCII STL file, shape (n, 3, 3)."""
    data = Path(path).read_bytes()
    if not data:
        raise ValueError("the file is empty")
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        if 84 + 50 * count == len(data):
            return _binary(data, count)
    if data[:5] == b"solid":
        return _ascii(data)
    if len(data) >= 84:
        raise ValueError(f"binary STL says {count} triangles, which does not fit a {len(data)} byte file")
    raise ValueError("neither a binary nor an ASCII STL")


def _binary(data, count):
    if count == 0:
        raise ValueError("the STL holds no triangles")
    record = np.dtype([("normal", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    return np.frombuffer(data, dtype=record, count=count, offset=84)["v"].astype(np.float64)


def _ascii(data):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("the ASCII STL is not UTF-8 text") from None
    verts = []
    for line in text.splitlines():
        parts = line.split()
        if parts[:1] == ["vertex"]:
            try:
                verts.append([float(v) for v in parts[1:4]])
            except ValueError:
                raise ValueError("an ASCII STL vertex line is not three numbers") from None
    if not verts or len(verts) % 3:
        raise ValueError("the ASCII STL has no complete triangles")
    return np.array(verts, dtype=np.float64).reshape(-1, 3, 3)


def _open_edges(tris):
    rounded = np.round(tris.astype(np.float64), WELD_DECIMALS)
    counts = Counter()
    for tri in rounded:
        pts = [tuple(p) for p in tri]
        for i in range(3):
            counts[tuple(sorted((pts[i], pts[(i + 1) % 3])))] += 1
    return sum(1 for used in counts.values() if used != 2)


def measure(tris):
    """Bounding box, volume and watertightness of the mesh."""
    pts = tris.reshape(-1, 3)
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    volume = abs(float(np.einsum("ij,ij->i", tris[:, 0], np.cross(tris[:, 1], tris[:, 2])).sum())) / 6.0
    open_edges = _open_edges(tris)
    return {
        "triangles": int(len(tris)),
        "size_mm": [float(v) for v in hi - lo],
        "min_mm": [float(v) for v in lo],
        "max_mm": [float(v) for v in hi],
        "volume_mm3": volume,
        "watertight": open_edges == 0,
        "open_edges": open_edges,
    }


def printable(tris, bed, nozzle=0.4):
    """One entry per print check: ok, the value measured, the limit, and a note."""
    m = measure(tris)
    size = m["size_mm"]
    low = tris[:, :, 2].min()
    flat = np.all(tris[:, :, 2] <= low + FLAT_TOL_MM, axis=1)
    cross = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    norm = np.linalg.norm(cross, axis=1)
    area = 0.5 * norm
    flat_area = float(area[flat].sum())
    below = np.zeros(len(tris), dtype=bool)
    moving = norm > 0
    below[moving] = (cross[moving, 2] / norm[moving]) < -np.sin(np.radians(OVERHANG_DEG)) - OVERHANG_TOL
    overhang_area = float(area[below & ~flat].sum())
    small_limit = SMALL_FACTOR * nozzle
    return {
        "fits_bed": {"ok": all(s <= b for s, b in zip(size, bed)), "value": size, "limit": list(bed),
                     "note": "each size of the whole part's bounding box is at most the bed size on that axis"},
        "watertight": {"ok": m["watertight"], "value": m["open_edges"], "limit": 0,
                       "note": "every edge is used by exactly two triangles"},
        "flat_base": {"ok": flat_area >= FLAT_BASE_MIN_MM2, "value": flat_area, "limit": FLAT_BASE_MIN_MM2,
                      "note": "area of triangles lying flat on the lowest plane, in mm2"},
        "overhang": {"ok": overhang_area == 0.0, "value": overhang_area, "limit": 0.0,
                     "note": "area of faces tilted more than the limit below the horizon, not counting the flat base"},
        "small_size": {"ok": min(size[0], size[1]) >= small_limit, "value": min(size[0], size[1]),
                       "limit": small_limit,
                       "note": "bounding box of the whole part: the smaller of size x and y against 2 times the nozzle"},
    }


def find_engine():
    """The PythonSCAD engine: BAMBU_CAD_ENGINE, else the default build, else pythonscad or openscad on PATH."""
    named = os.environ.get("BAMBU_CAD_ENGINE", "")
    if named and os.path.isfile(named):
        return named
    default = os.path.expanduser(DEFAULT_ENGINE)
    if os.path.isfile(default):
        return default
    for name in ("pythonscad", "openscad"):
        found = shutil.which(name)
        if found:
            return found
    raise ValueError(f"no PythonSCAD engine found. Looked at BAMBU_CAD_ENGINE, {DEFAULT_ENGINE}, and pythonscad and "
                     "openscad on the PATH. Build one with scripts/install_pythonscad.sh, or set BAMBU_CAD_ENGINE to "
                     "a program you have.")


def _stderr_tail(text):
    """The engine's last non-empty stderr line, at most 300 characters, as the end of an error."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return f": {lines[-1][:300]}" if lines else ""


def render(scad, out):
    """Run the engine on a .scad file and read back the STL it wrote."""
    engine = find_engine()
    if os.path.exists(out) and os.path.samefile(scad, out):
        raise ValueError("the STL to write is the model file itself: name another output file")
    if os.path.isfile(out):
        os.remove(out)             # an old file must never pass as this run's result
    try:
        proc = subprocess.run([engine, "-o", out, scad], capture_output=True, text=True,
                              timeout=RENDER_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ValueError(f"the engine did not finish in {RENDER_TIMEOUT_S} seconds") from None
    if proc.returncode != 0:
        raise ValueError(f"the engine exited with code {proc.returncode}{_stderr_tail(proc.stderr)}")
    if not os.path.isfile(out) or os.path.getsize(out) == 0:
        raise ValueError("the engine wrote no STL file")
    return {"stl": out, "triangles": int(len(read_stl(out)))}


def draw(tris, png):
    """One PNG with three flat views, top, front and side, at one scale, sizes in mm."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.collections import PolyCollection

    pts = tris.reshape(-1, 3)
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    half = float((hi - lo).max()) / 2 + 1
    views = (("top", 0, 1, "X (mm)", "Y (mm)"), ("front", 0, 2, "X (mm)", "Z (mm)"), ("side", 1, 2, "Y (mm)", "Z (mm)"))
    fig, axes = plt.subplots(1, 3, figsize=(12, 4))
    for ax, (title, a, b, xlabel, ylabel) in zip(axes, views):
        ax.add_collection(PolyCollection(tris[:, :, [a, b]], facecolor="#9bb7d4", edgecolor="#1f2d3d", linewidth=0.4))
        cx, cy = (lo[a] + hi[a]) / 2, (lo[b] + hi[b]) / 2
        ax.set_xlim(cx - half, cx + half)
        ax.set_ylim(cy - half, cy + half)
        ax.set_aspect("equal")
        ax.set_title(title)
        ax.set_xlabel(xlabel)
        ax.set_ylabel(ylabel)
    fig.tight_layout()
    fig.savefig(png, dpi=80)
    plt.close(fig)
    return png


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({"error": message}))
        sys.exit(1)


def build_parser():
    parser = _Parser(prog="part_check.py")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    sub.add_parser("engine")
    r = sub.add_parser("render")
    r.add_argument("scad")
    r.add_argument("out")
    m = sub.add_parser("measure")
    m.add_argument("stl")
    p = sub.add_parser("printable")
    p.add_argument("stl")
    p.add_argument("--bed", nargs=3, type=float, required=True, metavar=("X", "Y", "Z"))
    p.add_argument("--nozzle", type=float, default=0.4)
    d = sub.add_parser("draw")
    d.add_argument("stl")
    d.add_argument("png")
    return parser


def _run(args):
    if args.command == "engine":
        return {"engine": find_engine()}
    if args.command == "render":
        return render(args.scad, args.out)
    if args.command == "measure":
        return measure(read_stl(args.stl))
    if args.command == "printable":
        return printable(read_stl(args.stl), tuple(args.bed), args.nozzle)
    draw(read_stl(args.stl), args.png)
    return {"png": args.png}


def _fail(exc):
    """The error as one JSON object, exit code 1."""
    print(json.dumps({"error": str(exc) or type(exc).__name__}))
    return 1


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = _run(args)
    except Exception as exc:
        return _fail(exc)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
