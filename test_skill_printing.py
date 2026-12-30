"""The printing skill states the same numbers, names and limits as the code.

Each test reads the value from the skill text and from the code and compares them. Nothing here
touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_printing.py
"""

import inspect
import re
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from bpm import bambucommands, bambuconfig, bambuproject, bambutools  # noqa: E402

from tools import _guards, files, plate_check  # noqa: E402

SKILL_DIR = ROOT / "skills" / "printing"


def _skill() -> str:
    return (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")


def _ref() -> str:
    return (SKILL_DIR / "references" / "files-and-storage.md").read_text(encoding="utf-8")


def _line(start: str) -> str:
    found = [ln for ln in _skill().splitlines() if ln.startswith(start)]
    assert len(found) == 1, f"expected one line starting {start!r}, found {len(found)}"
    return found[0]


def _model(m) -> str:
    return m.name.replace("_PRO", " Pro").replace("_MINI", " Mini")


def test_frontmatter_and_size():
    text = _skill()
    front = text.split("---")[1].strip().splitlines()
    assert [ln.split(":")[0] for ln in front] == ["name", "description"]
    assert front[0] == "name: printing"
    assert len(front[1].removeprefix("description: ")) < 900
    assert len(text.splitlines()) < 250
    assert "(references/files-and-storage.md)" in text


def test_bed_types_match_plate_enum():
    stated = set(re.findall(r"`([a-z_]+)`", _line("`bed_type`:").split("Any other")[0])) - {"bed_type"}
    assert stated == {p.name.lower() for p in bambutools.PlateType if p.name != "NONE"}, stated


def test_calibration_choices_match_enum():
    listed = re.search(r" take (.+?) \(", _line("`bed_leveling`, `flow_calibration`"))[1]
    stated = set(re.findall(r"`(\w+)`", listed))
    assert stated == {m.name.lower() for m in bambutools.CalibrationMode}


def test_calibration_model_lists_match_library():
    for start, models in (("| `auto` for leveling and flow |", bambutools.AUTO_CALIBRATION_MODELS),
                          ("| Nozzle offset |", bambutools.NOZZLE_OFFSET_CALIBRATION_MODELS)):
        stated = {x.strip() for x in _line(start).split("|")[2].split(",")}
        assert stated == {_model(m) for m in models}, (start, stated)


def test_print_file_defaults():
    p = inspect.signature(files.print_file).parameters
    want = {k: p[k].default for k in ("bed_leveling", "flow_calibration", "nozzle_offset_calibration", "timelapse")}
    stated = dict(re.findall(r"`(\w+)` (True|False|\"auto\")", _line("Tool defaults:")))
    assert stated == {k: f'"{v}"' if isinstance(v, str) else str(v) for k, v in want.items()}, stated
    words = {True: "on", False: "off"}
    for key, param in (("bed_leveling", "bed_leveling"), ("flow_calibration", "flow_calibration"),
                       ("nozzle_offset_calibration", "nozzle_offset_calibration"), ("timelapse", "timelapse")):
        value = p[param].default
        assert _line(f"| `{key}` |").split("|")[2].split()[0] == words.get(value, value), key
        assert f"``{key}``" in files.print_file.__doc__, key


def test_tray_id_formulas():
    tray = lambda a, s: files._protocol_tray_id(SimpleNamespace(ams_id=a, slot_id=s))  # noqa: E731
    assert "`ams_id * 4 + slot_id`" in _line("| 4-slot AMS")
    assert all(tray(a, s) == a * 4 + s for a in range(4) for s in range(4))
    row = _line("| AMS HT")
    assert "`ams_id + slot_id`" in row
    first, second = map(int, re.search(r"first HT (\d+), second (\d+)", row).groups())
    assert (tray(128, 0), tray(129, 0)) == (first, second)
    assert f"gives {128 * 4}" in _skill()


def test_holders_in_the_mapping():
    s = _skill()
    assert "A holder may stand in the list beside an AMS tray" in s
    assert "A list of holders only prints without the AMS" in s
    assert "On two nozzles a holder that is not the one the filament was sliced for is refused" in s
    assert "use_ams=False" in s and "[128, -1, -1, 255]" in s


def test_external_holder_ids_and_sides():
    right = int(_line("| External holder, right or only").split("|")[2].split()[0])
    left = int(_line("| External holder, left").split("|")[2].split()[0])
    assert (right, left) == (bambutools.VIRTUAL_TRAY_MAIN_ID, bambutools.VIRTUAL_TRAY_DEPUTY_ID)
    m = re.search(r"Extruder (\d) is RIGHT, extruder (\d) is LEFT", _skill())
    assert files._HOLDER_EXTRUDER == {right: int(m[1]), left: int(m[2])}


def test_match_labels_and_distances():
    s = _skill()
    exc, good = re.search(r"colour distance under (\d+), or under (\d+)", s).groups()
    only = re.search(r"colour distance is under (\d+)", s)[1]
    assert (float(exc), float(good)) == (files._TYPE_MATCH_EXCELLENT_DISTANCE, files._TYPE_MATCH_GOOD_DISTANCE)
    assert float(only) == files._COLOR_ONLY_MATCH_DISTANCE
    for args in ((True, 0), (True, 100), (True, 999), (False, 0)):
        assert files._match_quality(*args)[1] in s


def test_plate_ceiling():
    stated = int(re.search(r"Plates numbered above (\d+) are ignored", _skill())[1])
    assert stated == inspect.signature(bambuproject.get_all_project_info).parameters["max_plates"].default


def test_speed_levels():
    stated = {n: int(v) for n, v in re.findall(r"`([a-z]+)` (\d)", _line("| Speed |"))}
    assert stated == {e.name.lower(): e.value for e in bambutools.SpeedLevel}


def test_guard_states():
    stated = re.search(r"blocked while the state is (\w+) or (\w+)", _skill()).groups()
    blocked = {s for s in ("IDLE", "PREPARE", "RUNNING", "PAUSE", "FINISH", "FAILED", "")
               if _guards.check_active_print_guard(
                   SimpleNamespace(printer_state=SimpleNamespace(gcode_state=s)), "x", "print_file")}
    assert set(stated) == blocked, blocked


def test_vibration_and_inspection_match_the_library_source():
    # The library's own checkout wins over the installed snapshot, which can lag it.
    source = ROOT.parent / "bambu-printer-manager" / "src" / "bpm" / "bambucommands.py"
    text = (source if source.exists() else Path(bambucommands.__file__)).read_text(encoding="utf-8")
    block = text[text.index("PRINT_3MF_FILE = {"):]
    code = {k: re.search(rf'"{k}": (True|False)', block)[1] == "True"
            for k in ("vibration_cali", "layer_inspect")}
    vib, layer = re.search(r"sends vibration (on|off) and first layer inspection (on|off)", _skill()).groups()
    assert {"vibration_cali": vib == "on", "layer_inspect": layer == "on"} == code, code


def test_ftps_timeout():
    stated = int(re.search(r"defaults to (\d+) seconds", _ref())[1])
    assert stated == bambuconfig.BambuConfig.__dataclass_fields__["ftps_connection_timeout"].default


def test_plate_check_comes_before_the_go_ahead():
    steps = re.findall(r"^\d\. (.+)$", _skill().split("## Order of work")[1].split("\n## ")[0], re.M)
    order = [next(i for i, s in enumerate(steps) if s.startswith(w))
             for w in ("Plate clear", "One summary", "`print_file`", "Check the start")]
    assert order == sorted(order), steps
    part = _skill().split("## Is the plate clear?")[1].split("\n## ")[0]
    spots = [part.index(w) for w in ("`check_plate(", "`send_gcode`", '`plate_clear="camera"`', '`plate_clear="user"`')]
    assert spots == sorted(spots), spots
    assert "Do not ask the user to look when the printer has a camera." in part
    assert int(re.search(r"counts for (\d+) minutes", part)[1]) * 60 == plate_check.GOOD_FOR_S
    for key in ("not_seen", "next"):
        assert f"`{key}`" in part and f"``{key}``" in plate_check.check_plate.__doc__, key


def test_confirm_wait_matches_the_code():
    assert float(re.search(r"watch the printer for up to (\d+) s", _skill())[1]) == _guards.CONFIRM_S


def test_named_tools_exist():
    from tools._registry import ANNOTATIONS

    names = set(re.findall(r"`((?:get|list|open|set|print|upload|download|delete|rename|create|refresh|preview|"
                           r"pause|resume|stop|skip|clear|check)_[a-z0-9_]+)(?:\(|`)", _skill() + _ref()))
    not_tools = {"print_error"}
    missing = names - not_tools - ANNOTATIONS.keys()
    assert not missing, missing


if __name__ == "__main__":
    import traceback

    failed = 0
    for tname, fn in sorted(globals().items()):
        if tname.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {tname}")
            except Exception:
                failed += 1
                print(f"FAIL {tname}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
