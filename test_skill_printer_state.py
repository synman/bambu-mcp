"""skills/printer-state states only numbers, codes and limits that the code still has.

Each test reads the skill text and the code value and compares them, so either side drifting turns
it red. Nothing here touches a printer or the network. SKILL_DIR may point at a copy.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_printer_state.py
"""

import dataclasses
import inspect
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from bpm.bambuconfig import BambuConfig, PrinterCapabilities  # noqa: E402
from bpm.bambuprinter import BambuPrinter  # noqa: E402
from bpm.bambustate import BambuClimate  # noqa: E402
from bpm.bambutools import (  # noqa: E402
    AirConditioningMode,
    PrinterModel,
    ServiceState,
    decodeError,
    decodeHMS,
    getPrinterModelBySerial,
    parseStage,
)

from data_collector import _RETENTION_SECONDS, PrinterDataCollector  # noqa: E402
from tools import climate, discovery, state  # noqa: E402
from tools._registry import ANNOTATIONS  # noqa: E402

SKILL_DIR = Path(os.environ.get("SKILL_DIR", ROOT / "skills" / "printer-state"))


def _read(name="SKILL.md"):
    return (SKILL_DIR / name).read_text()


def _flat(name="SKILL.md"):
    return " ".join(_read(name).split())


def _says(*phrases):
    text = _flat()
    for phrase in phrases:
        assert phrase in text, f"skill no longer says: {phrase}"


def _rows(text):
    return [[c.strip() for c in line.strip().strip("|").split("|")]
            for line in text.splitlines() if line.startswith("|")]


def test_frontmatter_is_name_and_description_within_limits():
    text = _read()
    head = text.split("---")[1]
    assert re.findall(r"^(\w+):", head, re.M) == ["name", "description"]
    assert "name: printer-state" in head
    assert len(" ".join(head.split("description: >-")[1].split())) < 900
    assert len(text.splitlines()) < 250


def test_every_tool_the_skill_names_is_registered():
    named = set(re.findall(r"`((?:get|set|start|stop|pause|resume|clear|send|add|remove|update|disconnect|discover|"
                           r"force|trigger|dump|truncate|skip|rename)_[a-z_]+)[`(]", _read())) - {"set_airduct"}  # an MQTT command, not a tool
    assert named, "no tool names found"
    assert not named - set(ANNOTATIONS), named - set(ANNOTATIONS)


def test_stage_table_is_exactly_the_decoder():
    rows = {int(r[0]): r[1] for r in _rows(_read("references/stage-codes.md")) if r[0].isdigit()}
    real = {i: parseStage(i) for i in range(1, 256) if not parseStage(i).startswith("Stage [")}
    assert rows == real, set(rows.items()) ^ set(real.items())
    assert parseStage(0) == parseStage(-1) == ""
    for code, label in re.findall(r"(\d+) ([A-Z][a-z]+(?: [a-z]+)*)(?=[,.])", _flat().split("## Stages")[1].split("## Errors")[0]):
        assert parseStage(int(code)) == label, (code, label)


def test_service_states_and_timeouts():
    text = _read()
    for member in ServiceState:
        if member is not ServiceState.NO_STATE:
            assert f"`{member.name}`" in text, member.name
    fields = {f.name: f.default for f in dataclasses.fields(BambuConfig)}
    _says(f"no report for {fields['watchdog_timeout']} s")
    default = inspect.signature(discovery.discover_printers).parameters["timeout_seconds"].default
    _says(f"default {default} s")


def test_error_codes_and_severity():
    cancel = decodeError(50348044)
    assert cancel["code"] == "HMS_0300-400C" and cancel["severity"] == "Fatal"
    _says("50348044 (`HMS_0300-400C`", "decodes as Fatal")
    for mask, word in ((0x00, "Fatal"), (0x01, "Error"), (0x02, "Warning"), (0x03, "Info")):
        assert decodeHMS([{"attr": 0x03000000 | mask << 16, "code": 1}])[0]["severity"] == word
    _says("00 Fatal, 01 Error, 02 Warning, other Info", "03 mainboard, 05 and 12 AMS, 07 toolhead, 0B camera")
    for byte, module in ((0x03, "Mainboard"), (0x05, "AMS"), (0x12, "AMS"), (0x07, "Toolhead"),
                         (0x0B, "Webcam"), (0x10, "HMS")):
        assert decodeHMS([{"attr": byte << 24, "code": 1}])[0]["module"] == module


def test_historical_rule_is_positional():
    hms = {"type": "device_hms", "severity": "Error", "is_critical": True}
    with_error = state._apply_hms_historical([{"type": "device_error"}, hms, hms])
    assert [e.get("severity") for e in with_error] == [None, "Error", "Historical"]
    without = state._apply_hms_historical([hms, hms])
    assert [e["severity"] for e in without] == ["Historical", "Historical"]
    _says("only the **first** `device_hms` stays active")


def test_chamber_threshold_and_modes():
    src = inspect.getsource(BambuPrinter.set_chamber_temp_target)
    threshold = re.search(r"value < (\d+):", src).group(1)
    _says(f"below {threshold} to cooling mode", f"{threshold} and above to heating mode")
    assert (AirConditioningMode.COOL_MODE, AirConditioningMode.HEAT_MODE) == (0, 1)
    _says("`airduct_mode` 0 cooling, 1 heating, -1 none")
    assert BambuClimate().airduct_mode == -1
    names = {f.name for f in dataclasses.fields(BambuClimate)}
    assert {"air_filtration_on", "airduct_sub_mode", "airduct_mode"} <= names
    caps = {f.name for f in dataclasses.fields(PrinterCapabilities)}
    assert {"has_cooling_filter", "has_chamber_temp"} <= caps


def test_fan_names_and_range():
    src = inspect.getsource(climate.set_fan_speed)
    fans = re.findall(r'"(\w+)": "set_\w+_fan_speed_target_percent"', src)
    _says("one of " + ", ".join(f"`{f}`" for f in fans))
    low, high = re.search(r"if not (\d+) <= speed_percent <= (\d+)", src).groups()
    _says(f"{low} to {high}")
    assert inspect.signature(climate.set_nozzle_temp).parameters["extruder"].default == 0
    _says("`set_nozzle_temp(temp, extruder=0)`")


def test_idle_timeout_and_homing_match_the_calibration_constants():
    src = (ROOT / "calibration" / "corner_calibration.py").read_text()

    def const(name):
        return re.search(rf"^{name}\s*=\s*(\d+)", src, re.M).group(1)

    _says(f"to {const('T_IDLE')} C about {const('IDLE_NOZZLE_HEAT_TIMEOUT_S')} s")
    homing = re.search(r"takes about (\d+) s", _flat()).group(1)
    assert int(homing) < int(const("HOME_TIMEOUT_SECONDS")) <= int(homing) + 20


def test_history_fields_and_window():
    _says(f"rolling {_RETENTION_SECONDS // 60} minutes")
    section = _flat().split("## History")[1].split("## Refusals")[0]
    base = [n for n in PrinterDataCollector.COLLECTION_NAMES if not n.endswith("_target")]
    for name in base:
        assert f"`{name}`" in section, name
    targets = [n for n in PrinterDataCollector.COLLECTION_NAMES if n.endswith("_target")]
    assert len(targets) == 4 and "`_target` series for each of the four temperatures" in section


def test_serial_prefixes_and_models():
    rows = _rows(_read("references/fans-and-models.md").split("## Serial prefix")[1])
    pairs = {p: m for r in rows[2:] for p, m in zip(r[::2], r[1::2])}
    assert pairs.pop("other") == "UNKNOWN"
    for prefix, model in pairs.items():
        assert getPrinterModelBySerial(prefix + "0000").name == model, prefix
    assert set(pairs.values()) == {m.name for m in PrinterModel} - {"UNKNOWN"}


if __name__ == "__main__":
    import traceback

    failed = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
