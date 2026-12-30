"""Slice a checked part by the user's own saved slicer project, with Bambu Studio or OrcaSlicer.

The part's mesh replaces the one object in the saved project; the slicer then slices that project from the command
line. Every command prints ONE JSON object on stdout. A failure prints {"error": "<plain reason>"} and exits 1.
Run: python3 slice_part.py COMMAND ... (see SKILL.md). Standard library and numpy only; reads STL through part_check.py.
"""

import argparse
import html
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("part_check", _HERE / "part_check.py")
_part_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_part_check)

import numpy as np  # noqa: E402  part_check says so plainly when numpy is missing

read_stl = _part_check.read_stl

PROJECT = "Metadata/project_settings.config"
SAVED_MODEL = "3D/3dmodel.model"
SAVED_SETTINGS = "Metadata/model_settings.config"
MESH = "3D/Objects/object_1.model"
MESH_RELS = "3D/_rels/3dmodel.model.rels"
KEPT = ("[Content_Types].xml", "_rels/.rels", PROJECT, "Metadata/slice_info.config", "Metadata/filament_sequence.json")
WELD_DECIMALS = 5                  # points are rounded to 1e-5 mm before they are merged
SLICE_TIMEOUT_S = 900
ERROR_TAIL_CHARS = 300
PRINTER_ID_RE = re.compile(r"[A-Za-z0-9-]{1,16}")
APPS = ("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
        "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer")
PATH_NAMES = ("bambu-studio", "orca-slicer")
NO_SLICER = ("no slicer found. Install Bambu Studio or OrcaSlicer, or set BAMBU_CAD_SLICER to its program.")
SLICED = "out.gcode.3mf"
_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'
_NS = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
       'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
       'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p"')


def _open(data, wrong):
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError(wrong) from None


def _box(points, key):
    """The (min_x, min_y, size_x, size_y) around a list of "XxY" points."""
    try:
        pts = [tuple(float(v) for v in point.split("x")) for point in points]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    except (ValueError, TypeError, AttributeError, IndexError):
        raise ValueError(f"{PROJECT} has no readable {key}") from None
    if len(pts) < 3:
        raise ValueError(f"{PROJECT} has no readable {key}")
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


def _bed(settings_bytes):
    """The bed's box from printable_area in the project settings."""
    try:
        areas = json.loads(settings_bytes.decode("utf-8"))["printable_area"]
    except (ValueError, TypeError, KeyError):
        raise ValueError(f"{PROJECT} has no readable printable_area") from None
    return _box(areas, "printable_area")


def _reach(settings_bytes, plate, extruder):
    """The box the part's nozzle reaches, or None when the plate leaves the nozzle to the slicer."""
    areas = json.loads(settings_bytes.decode("utf-8")).get("extruder_printable_area")
    if not areas or len(areas) < 2 or plate.get("filament_map_mode") != "Manual":
        return None
    nozzles = plate.get("filament_maps", "").split()
    slot = int(extruder)
    nozzle = nozzles[slot - 1] if 1 <= slot <= len(nozzles) else ""
    if not nozzle.isdigit() or not 1 <= int(nozzle) <= len(areas):
        raise ValueError(f"the plate names no nozzle for filament {extruder}")
    return _box(areas[int(nozzle) - 1].split(","), "extruder_printable_area")


def _weld(tris):
    """The unique points, rounded to WELD_DECIMALS, and each triangle's three point indexes."""
    points, index = np.unique(np.round(tris.reshape(-1, 3), WELD_DECIMALS), axis=0, return_inverse=True)
    return points, index.reshape(-1)


def _mesh_xml(points, faces):
    verts = "".join(f'     <vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>\n' for x, y, z in points)
    tris = "".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in faces)
    return (f'{_HEAD}<model unit="millimeter" xml:lang="en-US" {_NS}>\n'
            ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n'
            '  <object id="1" p:UUID="00010000-81cb-4c03-9d28-80fed5dfa1dc" type="model">\n   <mesh>\n'
            f'    <vertices>\n{verts}    </vertices>\n    <triangles>\n{tris}    </triangles>\n   </mesh>\n'
            '  </object>\n </resources>\n <build/>\n</model>\n').encode("utf-8")


def _wrapper_xml(application, tx, ty):
    return (f'{_HEAD}<model unit="millimeter" xml:lang="en-US" {_NS}>\n'
            + (f" {application}\n" if application else "")
            + ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n'
            '  <object id="2" p:UUID="00000002-61cb-4c03-9d28-80fed5dfa1dc" type="model">\n   <components>\n'
            f'    <component p:path="/{MESH}" objectid="1" p:UUID="00010000-b206-40ff-9872-83e8017abed1" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n   </components>\n  </object>\n </resources>\n'
            ' <build p:UUID="2c7c17d8-22b5-4d84-8835-1976022ea369">\n'
            f'  <item objectid="2" p:UUID="00000002-b1ec-4553-aec9-835e5b724bb4" '
            f'transform="1 0 0 0 1 0 0 0 1 {tx:.6f} {ty:.6f} 0.000000" printable="1"/>\n'
            ' </build>\n</model>\n').encode("utf-8")


def _settings_xml(name, extruder, faces, plate):
    safe = html.escape(name, quote=True)
    nozzle_choice = "".join(f'    <metadata key="{key}" value="{value}"/>\n' for key, value in plate.items())
    return (f'{_HEAD}<config>\n  <object id="2">\n'
            f'    <metadata key="name" value="{safe}"/>\n    <metadata key="extruder" value="{extruder}"/>\n'
            f'    <metadata face_count="{faces}"/>\n    <part id="1" subtype="normal_part">\n'
            f'      <metadata key="name" value="{safe}"/>\n'
            '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
            f'      <mesh_stat face_count="{faces}" edges_fixed="0" degenerate_facets="0" facets_removed="0" '
            'facets_reversed="0" backwards_edges="0"/>\n    </part>\n  </object>\n'
            '  <plate>\n    <metadata key="plater_id" value="1"/>\n    <metadata key="plater_name" value=""/>\n'
            f'    <metadata key="locked" value="false"/>\n{nozzle_choice}    <model_instance>\n'
            '      <metadata key="object_id" value="2"/>\n      <metadata key="instance_id" value="0"/>\n'
            '      <metadata key="identify_id" value="1"/>\n    </model_instance>\n  </plate>\n</config>\n')


def swap_mesh(project_bytes, tris, name="part"):
    """A new project: the saved one's kept entries, and the part's mesh in place of the saved object."""
    wrong = "not a slicer project"
    with _open(project_bytes, wrong) as z:
        names = z.namelist()
        if not {PROJECT, SAVED_MODEL, SAVED_SETTINGS} <= set(names):
            raise ValueError(wrong)
        if any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in names):
            raise ValueError("this file is already sliced: give the saved project")
        kept = {n: z.read(n) for n in KEPT if n in names}
        old_model = z.read(SAVED_MODEL).decode("utf-8")
        old_settings = z.read(SAVED_SETTINGS).decode("utf-8")
        project_settings = z.read(PROJECT)
        bed_x0, bed_y0, bed_x, bed_y = _bed(project_settings)
    if old_settings.count("<object ") != 1:
        raise ValueError("the project must hold one object")
    block = re.search(r"<object .*?</object>", old_settings, re.S).group(0)
    found = re.search(r'<metadata key="extruder" value="(\d+)"', block)
    extruder = found.group(1) if found else "1"
    plate_block = re.search(r"<plate>.*?</plate>", old_settings, re.S)
    plate = dict(re.findall(r'<metadata key="(filament_\w*map\w*)" value="([^"]*)"',
                            plate_block.group(0) if plate_block else ""))
    reach = _reach(project_settings, plate, extruder)

    points, index = _weld(tris)
    lo, hi = points.min(axis=0), points.max(axis=0)
    size = hi - lo
    if size[0] > bed_x or size[1] > bed_y:
        raise ValueError(f"the part is {size[0]:g} x {size[1]:g} mm, larger than the bed "
                         f"{bed_x:g} x {bed_y:g} mm")
    mid = (lo + hi) / 2
    local = points - np.array([mid[0], mid[1], lo[2]])
    centre = [bed_x0 + bed_x / 2, bed_y0 + bed_y / 2]
    if reach:
        if size[0] > reach[2] or size[1] > reach[3]:
            raise ValueError(f"the part is {size[0]:g} x {size[1]:g} mm, larger than the {reach[2]:g} x {reach[3]:g} mm "
                             "its nozzle reaches")
        for i in (0, 1):
            low, high = reach[i] + size[i] / 2, reach[i] + reach[i + 2] - size[i] / 2
            centre[i] = centre[i] if low <= centre[i] <= high else (low + high) / 2
    faces = index.reshape(-1, 3)
    application = re.search(r'<metadata name="Application">[^<]*</metadata>', old_model)

    entries = dict(kept)
    entries[MESH] = _mesh_xml(local, faces)
    entries[SAVED_MODEL] = _wrapper_xml(application.group(0) if application else "", *centre)
    entries[MESH_RELS] = (f'{_HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
                          f' <Relationship Target="/{MESH}" Id="rel-1" Type="{_REL_TYPE}"/>\n'
                          "</Relationships>\n").encode("utf-8")
    entries[SAVED_SETTINGS] = _settings_xml(name, extruder, len(faces), plate).encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for entry, data in entries.items():
            z.writestr(entry, data)
    return out.getvalue(), {
        "triangles": int(len(faces)), "points": int(len(points)), "size_mm": [round(float(v), 3) for v in size],
        "placed_at_mm": [round(centre[0], 3), round(centre[1], 3), round(float(size[2]) / 2, 3)],
        "extruder": extruder, "bed_mm": [bed_x, bed_y],
        "reach_mm": [round(v, 3) for v in (reach or (bed_x0, bed_y0, bed_x, bed_y))],
    }


def _kind(path):
    return "orca" if "orca" in Path(path).name.lower() else "bambu"


def find_slicer(environ, which, exists):
    """The slicer program and its kind: BAMBU_CAD_SLICER, then the apps, then the PATH names."""
    chosen = environ.get("BAMBU_CAD_SLICER", "")
    if chosen and exists(chosen):
        return chosen, _kind(chosen)
    for path in APPS:
        if exists(path):
            return path, _kind(path)
    for name in PATH_NAMES:
        found = which(name)
        if found:
            return found, _kind(found)
    raise ValueError(NO_SLICER)


def slice_command(slicer, kind, out_dir, project):
    """The command line that slices the project into out_dir. Orca first needs --allow-newer-file."""
    flag = ["--allow-newer-file"] if kind == "orca" else []
    return [slicer, *flag, "--slice", "1", "--outputdir", out_dir, "--export-3mf", SLICED, project]


def _slice_info(sliced_bytes):
    with _open(sliced_bytes, "not a sliced 3MF file") as z:
        names = z.namelist()
        if "Metadata/plate_1.gcode" not in names:
            raise ValueError("this file holds no sliced plate")
        return z.read("Metadata/slice_info.config").decode("utf-8")


def _plate_value(info_text, key):
    try:
        plate = ET.fromstring(info_text).find("plate")
    except ET.ParseError:
        raise ValueError("slice_info.config is not XML") from None
    if plate is None:
        raise ValueError("slice_info.config has no plate")
    for meta in plate.findall("metadata"):
        if meta.get("key") == key:
            return meta.get("value") or ""
    return None


def read_sliced(sliced_bytes):
    """The time, weight, printer id, support flag and object names of plate 1."""
    info = _slice_info(sliced_bytes)
    prediction = _plate_value(info, "prediction")
    weight = _plate_value(info, "weight")
    if prediction is None or weight is None:
        raise ValueError("slice_info.config lacks prediction or weight")
    try:
        plate = ET.fromstring(info).find("plate")
    except ET.ParseError:
        raise ValueError("slice_info.config is not XML") from None
    return {
        "print_time_s": int(float(prediction)),
        "weight_g": float(weight),
        "printer_model_id": _plate_value(info, "printer_model_id") or "",
        "support_used": (_plate_value(info, "support_used") or "").lower() in ("1", "true"),
        "objects": [o.get("name", "") for o in plate.findall("object")],
    }


def set_printer_model_id(sliced_bytes, model_id):
    """The same sliced file with its one printer_model_id value set; no other byte of any entry changes."""
    if not PRINTER_ID_RE.fullmatch(model_id):
        raise ValueError(f"printer_model_id is 1 to 16 letters, digits or -, got {model_id!r}")
    info = _slice_info(sliced_bytes)
    current = _plate_value(info, "printer_model_id")
    if current and current != model_id:
        raise ValueError(f"the sliced file already names printer {current}, not {model_id}")
    new_info, count = re.subn(r'(<metadata key="printer_model_id" value=")[^"]*(")',
                              lambda m: m.group(1) + model_id + m.group(2), info, count=1)
    if count != 1:
        raise ValueError("the sliced file has no printer_model_id to set")
    with _open(sliced_bytes, "not a sliced 3MF file") as src:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for item in src.infolist():
                data = new_info.encode("utf-8") if item.filename == "Metadata/slice_info.config" else src.read(item)
                z.writestr(item, data)
    return out.getvalue()


def _run_slicer(slicer, kind, project, out_dir):
    """Run the slicer with no shell; a failure names its return code and its last output line."""
    out_dir, project = os.path.abspath(out_dir), os.path.abspath(project)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, SLICED)
    if os.path.exists(path) and os.path.samefile(project, path):
        raise ValueError(f"the project to slice is {SLICED} in the output folder: name another output folder")
    if os.path.isfile(path):
        os.remove(path)            # an old sliced file must never pass as this run's result
    cmd = slice_command(slicer, kind, out_dir, project)
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", timeout=SLICE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ValueError(f"the slicer did not finish in {SLICE_TIMEOUT_S} seconds") from None
    if done.returncode != 0:
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        last = lines[-1].strip()[:ERROR_TAIL_CHARS] if lines else ""
        raise ValueError(f"the slicer returned {done.returncode}" + (f": {last}" if last else ""))
    if not os.path.isfile(path):
        raise ValueError(f"the slicer wrote no {SLICED}")
    return path


def build_parser():
    parser = _Parser(prog="slice_part.py")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    sub.add_parser("slicer")
    s = sub.add_parser("swap")
    s.add_argument("project")
    s.add_argument("stl")
    s.add_argument("out")
    s.add_argument("--name", default="part")
    sl = sub.add_parser("slice")
    sl.add_argument("project")
    sl.add_argument("out_dir")
    sl.add_argument("--printer-model-id", default="")
    i = sub.add_parser("info")
    i.add_argument("sliced")
    return parser


def _run(args):
    if args.command == "slicer":
        path, kind = find_slicer(os.environ, shutil.which, os.path.isfile)
        return {"slicer": path, "kind": kind}
    if args.command == "swap":
        data, info = swap_mesh(Path(args.project).read_bytes(), read_stl(args.stl), args.name)
        Path(args.out).write_bytes(data)
        return info
    if args.command == "info":
        return read_sliced(Path(args.sliced).read_bytes())
    path, kind = find_slicer(os.environ, shutil.which, os.path.isfile)
    sliced_path = _run_slicer(path, kind, args.project, args.out_dir)
    sliced = Path(sliced_path).read_bytes()
    if args.printer_model_id:
        sliced = set_printer_model_id(sliced, args.printer_model_id)
        Path(sliced_path).write_bytes(sliced)
    return {"sliced": sliced_path, "slicer": path, "kind": kind, **read_sliced(sliced)}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({"error": message}))
        sys.exit(1)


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
