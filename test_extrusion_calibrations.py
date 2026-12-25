"""get_extrusion_calibrations reads the saved K table itself and never shows a default as a reading.

The H2D's tray report has no K. The value lives in the table the printer returns for
extrusion_cali_get. The tool asks bpm for a fresh table, joins each loaded tray to its row by
cali_idx, and turns a missing reply into an error. It has no path to a set, select or delete
command, so it works while a print runs.

Only session_manager is stubbed: nothing touches a printer, the network or the daemon.

Run directly (no pytest needed):  .venv/bin/python3 test_extrusion_calibrations.py
"""

import inspect
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import api_server  # noqa: E402
import session_manager as _sm_mod  # noqa: E402
import tools.filament as filament_mod  # noqa: E402
from bpm.bambuspool import BambuSpool  # noqa: E402
from tools._registry import ANNOTATIONS  # noqa: E402

ROWS = [
    {"cali_idx": 0, "extruder_id": 0, "filament_id": "GFA01", "k_value": "0.022000",
     "name": "Right Nozzle_HF_Bambu PLA Matte", "nozzle_diameter": "0.6", "nozzle_id": "HH00-0.6"},
    {"cali_idx": 2, "extruder_id": 0, "filament_id": "GFB00", "k_value": "0.024000",
     "name": "Right Nozzle_HF_Bambu ABS", "nozzle_diameter": "0.6", "nozzle_id": "HH00-0.6"},
]
SPOOLS = [
    BambuSpool(id=1, slot_id=1, ams_id=0, type="ABS", tray_info_idx="GFB00"),
    BambuSpool(id=2, slot_id=2, ams_id=0, type="ABS", tray_info_idx="GFB00", cali_idx=2),
    BambuSpool(id=16, slot_id=0, ams_id=128),
]


class _Printer:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def read_extrusion_calibrations(self, timeout=5.0):
        self.calls.append(timeout)
        if self.error:
            raise self.error
        return [dict(r) for r in ROWS]


class _Manager:
    def __init__(self, printer, gcode_state="FINISH"):
        self.printer = printer
        self.gcode_state = gcode_state

    def get_printer(self, name):
        return self.printer

    def get_state(self, name):
        return types.SimpleNamespace(spools=SPOOLS, gcode_state=self.gcode_state)


def _call(printer, gcode_state="FINISH"):
    original = filament_mod.session_manager
    filament_mod.session_manager = _Manager(printer, gcode_state)
    try:
        return filament_mod.get_extrusion_calibrations("H2D")
    finally:
        filament_mod.session_manager = original


def test_returns_the_table_and_joins_loaded_trays_by_cali_idx():
    p = _Printer()
    r = _call(p)
    assert p.calls == [5.0]
    assert [c["k_value"] for c in r["calibrations"]] == ["0.022000", "0.024000"]
    assert [(t["id"], t["cali_idx"], t["k"]) for t in r["trays"]] == [(1, -1, None), (2, 2, 0.024)], r


def test_no_reply_is_an_error_never_a_zero_or_an_empty_table():
    r = _call(_Printer(TimeoutError("no extrusion_cali_get reply within 5 seconds")))
    assert set(r) == {"error"} and "K table read failed" in r["error"], r


def test_a_session_that_is_down_is_an_error():
    r = _call(_Printer(ConnectionError("printer session is not connected")))
    assert set(r) == {"error"}, r
    assert _call(None) == {"error": "Printer 'H2D' not connected"}


def test_it_reads_the_same_while_a_print_runs():
    r = _call(_Printer(), gcode_state="RUNNING")
    assert len(r["calibrations"]) == 2 and "error" not in r


def test_it_has_no_write_path_and_is_declared_read_only():
    sig = inspect.signature(filament_mod.get_extrusion_calibrations)
    assert list(sig.parameters) == ["name"]
    fn = filament_mod.get_extrusion_calibrations
    src = inspect.getsource(fn).replace(fn.__doc__, "")
    for word in ("send_anything", "select_extrusion", "publish(", "user_permission="):
        assert word not in src, word
    title, read_only, destructive, idempotent, open_world = ANNOTATIONS["get_extrusion_calibrations"]
    assert (read_only, destructive) == (True, False)


def test_the_rest_twin_is_a_get_that_returns_the_tool_result():
    app = api_server._build_app()
    rules = [r for r in app.url_map.iter_rules() if r.rule == "/api/extrusion_calibrations"]
    assert len(rules) == 1 and rules[0].methods - {"HEAD", "OPTIONS"} == {"GET"}
    printer = _Printer()
    orig_p, orig_f = _sm_mod.session_manager.get_printer, filament_mod.session_manager
    _sm_mod.session_manager.get_printer = lambda name: printer
    filament_mod.session_manager = _Manager(printer)
    try:
        body = app.test_client().get("/api/extrusion_calibrations?printer=H2D").get_json()
    finally:
        _sm_mod.session_manager.get_printer = orig_p
        filament_mod.session_manager = orig_f
    assert [c["cali_idx"] for c in body["calibrations"]] == [0, 2], body


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
