"""skills/filament states numbers, enum values and limits; each is compared with the code.

Either side drifting turns a test red. Nothing here touches a printer: the few calls made use
stubs that capture what would be published.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_filament.py
"""

import inspect
import json
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from bpm import bambutools as bt  # noqa: E402
from bpm.bambucommands import FILAMENT_CATALOG  # noqa: E402
from bpm.bambuprinter import BambuPrinter  # noqa: E402
from bpm.bambustate import AMSUnitState, _fit_ams_unit_to_model  # noqa: E402
from tools import filament, nozzle  # noqa: E402
from tools.print_control import select_extrusion_calibration  # noqa: E402

SKILL = ROOT / "skills" / "filament" / "SKILL.md"
DRYING = ROOT / "skills" / "filament" / "references" / "drying.md"


def _skill():
    return SKILL.read_text()


def _rows(text, header):
    """Cells of each row of the table whose header line starts with *header*."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(header))
    rows = []
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        rows.append([c.strip().replace("`", "") for c in line.strip("|").split("|")])
    return rows


def _has(text, *needles):
    for needle in needles:
        assert needle in text, f"skill no longer says {needle!r}"


def _publisher(dual=False):
    sent = []
    fake = types.SimpleNamespace(
        client=types.SimpleNamespace(publish=lambda topic, body: sent.append(json.loads(body))),
        config=types.SimpleNamespace(serial_number="X", printer_model=bt.PrinterModel.UNKNOWN,
                                     capabilities=types.SimpleNamespace(has_dual_extruder=dual)),
        _clear_command_error=lambda *a: None,
    )
    return fake, sent


def test_frontmatter_and_size():
    text = _skill()
    head = text.split("---")[1].strip().splitlines()
    assert [line.split(":")[0] for line in head] == ["name", "description"], head
    assert head[0] == "name: filament"
    assert len(head[1].split(":", 1)[1].strip()) < 900
    assert len(text.splitlines()) < 250
    assert "](references/drying.md)" in text and DRYING.is_file()


def test_ams_model_table():
    rows = _rows(_skill(), "| model | Value |")
    assert [r[0] for r in rows] == [m.name for m in bt.AMSModel]
    for name, value, slots, temps, prefix in rows:
        model = bt.AMSModel[name]
        assert int(value) == model.value, name
        unit = AMSUnitState(ams_id=0, model=model)
        _fit_ams_unit_to_model(unit)
        if model != bt.AMSModel.UNKNOWN:
            assert int(slots) == len(unit.tray_exists), name
            assert bt.getAMSModelBySerial(prefix + "000") == model, name
        limits = filament._DRYER_TEMP_LIMITS.get(model.value)
        assert temps == (f"{limits[0]}-{limits[1]}" if limits else "none"), name
        assert (unit.dryer is not None) == bool(limits), name


def test_tray_numbering():
    text = _skill()
    rows = {r[0]: r for r in _rows(text, "| Tray | `tray_id` |")}
    assert rows["4-slot unit"][1].startswith("ams_id * 4 + slot (unit 0 slot 2 = 2, unit 1 slot 0 = 4)")
    assert rows["AMS HT"][1:] == ["ams_id + slot (128, a second unit 129)", "16, a second unit 17"]
    assert rows["External holder, only one or LEFT"][1] == str(bt.VIRTUAL_TRAY_DEPUTY_ID)
    assert rows["External holder, RIGHT (two-nozzle)"][1] == str(bt.VIRTUAL_TRAY_MAIN_ID)

    seen = []
    printer = types.SimpleNamespace(set_spool_details=lambda **k: seen.append(k["tray_id"]))
    units = [types.SimpleNamespace(ams_id=i) for i in (0, 1, 128)]
    manager = types.SimpleNamespace(get_printer=lambda n: printer,
                                    get_state=lambda n: types.SimpleNamespace(ams_units=units))
    original, filament.session_manager = filament.session_manager, manager
    try:
        for unit_id, slot in ((0, 2), (1, 0), (2, 0), (0, 254), (0, 255)):
            filament.set_ams_filament_setting("p", unit_id, slot, user_permission=True)
    finally:
        filament.session_manager = original
    assert seen == [2, 4, 128, 254, 255], seen

    source = inspect.getsource(BambuPrinter)
    assert "ams_id - 128 + 16" in source, "AMS HT spool id rule changed"


def test_ams_ht_commands_carry_the_units_own_id():
    fake, sent = _publisher()
    BambuPrinter.set_spool_details(fake, 128, "GFA00")
    BambuPrinter.select_extrusion_calibration_profile(fake, 128, 1)
    ids = [tuple(m["print"][k] for k in ("ams_id", "slot_id", "tray_id")) for m in sent]
    assert ids == [(128, 0, 0), (128, 0, 128)]
    _has(_skill(), "`ams_id` 128, `slot_id` 0, `tray_id` 0", "`ams_id` 128, `slot_id` 0 and `tray_id` 128")


def test_clearing_and_default_color():
    fake, sent = _publisher()
    BambuPrinter.set_spool_details(fake, 0, "no_filament", tray_type="PLA", tray_color="red")
    BambuPrinter.set_spool_details(fake, 0, "GFA00", tray_color="")
    assert sent[0]["print"]["tray_type"] == "" and sent[0]["print"]["tray_color"] == "FFFFFF00"
    assert sent[1]["print"]["tray_color"] == "FFFFFFFF"
    _has(_skill(), "an omitted `color` becomes opaque white", 'filament_id="no_filament"')


def test_waits_and_dryer_limits():
    text = _skill()
    params = inspect.signature(filament.start_ams_dryer).parameters
    wait = inspect.signature(filament._await_dryer_start).parameters["timeout"].default
    read = inspect.signature(BambuPrinter.read_extrusion_calibrations).parameters["timeout"].default
    _has(text,
         f"wait {filament._CHANGE_REPLY_WAIT_S:g} s for a refusal",
         f"HOURS, 1-{filament._DRYER_MAX_HOURS}",
         f"Defaults {params['target_temp'].default} °C, {params['duration_hours'].default} h",
         f"waits up to {wait:g} s",
         f"within {wait:g}s",
         f"no reply comes in {read:g} s")


def test_active_print_guard_claims():
    text = _skill()
    guarded = (filament.load_filament, filament.unload_filament, nozzle.set_nozzle_config, nozzle.swap_tool)
    unguarded = (filament.send_ams_control_command, select_extrusion_calibration)
    for fn in guarded:
        assert "check_active_print_guard" in inspect.getsource(fn), fn.__name__
    for fn in unguarded:
        assert "check_active_print_guard" not in inspect.getsource(fn), fn.__name__
    _has(text, "Both are blocked in `RUNNING` and `PREPARE`",
         "`set_nozzle_config` and `swap_tool` are blocked in `RUNNING` and `PREPARE`",
         "This tool has no active-print guard", "No active-print guard: call only when idle")
    guard = (ROOT / "tools" / "_guards.py").read_text()
    assert 'in ("RUNNING", "PREPARE")' in guard


def test_settings_and_control_commands():
    text = _skill()
    for setting in bt.AMSUserSetting:
        _has(text, f"`{setting.name.lower()}`")
    assert [r[0] for r in _rows(text, "| `cmd` | Effect |")] == [c.name for c in bt.AMSControlCommand]


def test_tray_states_and_nozzle_values():
    text = _skill()
    for state in bt.TrayState:
        _has(text, f"`{state.name}` {state.value}")
    rows = {r[0]: r[1] for r in _rows(text, "| Field | Accepted by `set_nozzle_config` |")}
    diameters = [d.value for d in bt.NozzleDiameter if d.value]
    assert rows["diameter"].split(" (")[0] == ", ".join(str(d) for d in diameters)
    for field, enum in (("nozzle_type", bt.NozzleType), ("flow_type", bt.NozzleFlowType)):
        assert rows[field].split(", ") == [m.name.lower() for m in enum if m.name != "UNKNOWN"], field
    for material in (bt.NozzleType.BRASS, bt.NozzleType.E3D):
        try:
            bt.build_nozzle_identifier(bt.NozzleFlowType.STANDARD, material, 0.4)
        except ValueError:
            continue
        raise AssertionError(f"{material.name} now works on two-nozzle printers")


def test_refusal_codes_and_dryer_states():
    text = DRYING.read_text()
    codes = [(int(r[0]), r[1]) for r in _rows(text, "| Code | Name |")]
    assert codes == [(m.value, m.name) for m in bt.AMSDryerRefusal]
    states = [(r[0], int(r[1])) for r in _rows(text, "| State | Value |")]
    assert states == [(m.name, m.value) for m in bt.AMSHeatingState]
    for sub in bt.AMSDryerSubStatus:
        _has(text, f"`{sub.name}`")


def test_drying_presets_match_the_catalog():
    by_code = {f["tray_info_idx"]: f for f in FILAMENT_CATALOG}
    rows = _rows(DRYING.read_text(), "| Material | Code |")
    assert len(rows) >= 10
    for material, code, *cells, limit in rows:
        profile = by_code[code]
        want = [f"{profile['drying_temp_' + when][unit]} / {profile['drying_hours_' + when][unit]}"
                for unit in ("AMS_2_PRO", "AMS_HT") for when in ("idle", "print")]
        assert cells == want, (material, cells, want)
        assert float(limit) == float(profile["drying_heat_distortion_temp"]), material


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
