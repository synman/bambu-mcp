"""skills/raw-commands states numbers, enum values and limits. This pins them to the code.

Either side drifting turns a test red: each test reads the skill text AND the value the code uses.
No printer and no network.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_raw_commands.py
"""

import inspect
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bpm import bambucommands, bambuconfig, bambudiscovery, bambuprinter, bambustate, bambutools, filetunnel  # noqa: E402

from camera import protocol as camera_protocol  # noqa: E402
from tools import _guards, commands, discovery, print_control  # noqa: E402
from tools._registry import ANNOTATIONS  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent / "skills" / "raw-commands"


def _text(name: str = "SKILL.md") -> str:
    return (SKILL_DIR / name).read_text(encoding="utf-8")


def _section(name: str, heading: str) -> str:
    body = _text(name).split(f"\n## {heading}\n", 1)[1]
    return body.split("\n## ", 1)[0]


def _rows(block: str) -> list[list[str]]:
    rows = []
    for line in block.splitlines():
        if line.startswith("|") and not line.startswith("|---"):
            rows.append([c.strip().strip("`") for c in line.strip("|").split("|")])
    return rows


class _Printer:
    def __init__(self, state: str):
        self.printer_state = SimpleNamespace(gcode_state=state)
        self.sent: list[str] = []

    def send_gcode(self, gcode):
        self.sent.append(gcode)

    def send_anything(self, payload):
        self.sent.append(payload)


def _with_printer(printer, fn):
    saved = print_control.session_manager.get_printer
    print_control.session_manager.get_printer = lambda name: printer
    try:
        return fn()
    finally:
        print_control.session_manager.get_printer = saved


def test_frontmatter_and_links():
    text = _text()
    front = text.split("---\n")[1]
    keys = [line.split(":", 1)[0] for line in front.strip().splitlines()]
    assert keys == ["name", "description"], keys
    assert "name: raw-commands" in front
    assert len(front.split("description:", 1)[1].strip()) < 900
    assert len(text.splitlines()) < 250
    links = set(re.findall(r"\]\((references/[^)]+)\)", text))
    files = {f"references/{p.name}" for p in (SKILL_DIR / "references").glob("*.md")}
    assert links == files, (links, files)


def test_every_tool_named_in_the_tables_exists():
    named = set()
    for block in (_section("SKILL.md", "Use the dedicated tool first"), _section("SKILL.md", "Check the result")):
        named |= set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", block))
    for row in _rows(_section("references/protocol.md", "Command names")):
        named |= set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", row[-1] if len(row) == 3 else ""))
    not_tools = {"gcode_state", "stage_id", "stage_name", "user_permission", "project_file_command", "project_file"}
    missing = sorted(n for n in named - not_tools if n not in ANNOTATIONS)
    assert not missing, missing


def test_blocked_states_match_the_guard():
    row = next(r for r in _rows(_section("SKILL.md", "What the two tools refuse")) if r[0].startswith("Active print"))
    stated = set(re.findall(r"`([A-Z]+)`", row[0]))
    states = ("IDLE", "PREPARE", "RUNNING", "PAUSE", "FINISH", "FAILED", "SLICING", "INIT", "")
    blocked = {s for s in states if _guards.check_active_print_guard(_Printer(s), "p", "op")}
    assert stated == blocked, (stated, blocked)
    assert row[1:] == ["yes", "**no**"], row


def test_the_guard_blocks_a_printer_whose_state_cannot_be_read():
    class Unreadable:
        @property
        def printer_state(self):
            raise RuntimeError("no telemetry")

    said = _guards.check_active_print_guard(Unreadable(), "p", "op")
    assert said and "could not be read" in said["error"], said


def test_the_raw_tools_screen_no_content_and_mqtt_ignores_a_print():
    rows = {r[0]: r[1:] for r in _rows(_section("SKILL.md", "What the two tools refuse"))}
    printer = _Printer("IDLE")
    out = _with_printer(printer, lambda: print_control.send_gcode("p", "M502", user_permission=True))
    screened = not printer.sent
    assert rows["Dangerous code or command"][0] == ("yes" if screened else "**no**"), out
    printer = _Printer("RUNNING")
    saved = commands.session_manager.get_printer
    commands.session_manager.get_printer = lambda name: printer
    try:
        payload = json.dumps({"print": {"command": "gcode_line", "param": "G28\n"}})
        result = commands.send_mqtt_command("p", payload, user_permission=True)
    finally:
        commands.session_manager.get_printer = saved
    assert result.get("success") and printer.sent, result
    assert rows["Active print (`gcode_state` `RUNNING` or `PREPARE`)"][1] == "**no**"
    for tool in (print_control.send_gcode, commands.send_mqtt_command):
        assert inspect.signature(tool).parameters["user_permission"].default is False


def test_publish_is_qos_zero():
    assert "QoS 0" in _text()
    assert "qos=" not in inspect.getsource(bambuprinter)


def test_stage_table_matches_parse_stage():
    rows = _rows(_section("references/codes-and-enums.md", "Stage codes (`stg_cur`)"))[1:]
    stated = {int(code): label for code, label in rows}
    real = {n: bambutools.parseStage(n) for n in range(-1, 1000)}
    real = {n: v for n, v in real.items() if v and v != f"Stage [{n}]"}
    assert stated == real, {k: (stated.get(k), real.get(k)) for k in set(stated) | set(real) if stated.get(k) != real.get(k)}
    assert "`Stage [99]`" in _text("references/codes-and-enums.md")
    assert bambutools.parseStage(99) == "Stage [99]"


def test_models_prefixes_and_series():
    rows = _rows(_section("references/codes-and-enums.md", "Models and serial prefixes"))[1:]
    stated = {r[0]: (r[1], r[2]) for r in rows}
    assert set(stated) == {m.name for m in bambutools.PrinterModel} - {"UNKNOWN"}
    for name, (prefix, series) in stated.items():
        model = bambutools.getPrinterModelBySerial(prefix + "X" * 12)
        assert model.name == name, (prefix, model.name, name)
        assert bambutools.getPrinterSeriesByModel(model).name == series, name


def test_enum_tables():
    name = "references/codes-and-enums.md"
    tool_rows = _rows(_section(name, "Active tool"))[1:]
    assert {r[0]: int(r[1]) for r in tool_rows} == {m.name: m.value for m in bambutools.ActiveTool}
    block = _section(name, "Plate types, speed, AMS control, session")
    pairs = {r[0]: int(r[1]) for r in _rows(block) if r[1].isdigit()}
    real = {m.name: m.value for e in (bambutools.PlateType, bambutools.SpeedLevel) for m in e}
    assert pairs == real, (pairs, real)
    ams = block.split("`AMSControlCommand`:", 1)[1].split("Session state", 1)[0]
    assert set(re.findall(r"`([A-Z]+)`", ams)) == set(bambutools.AMSControlCommand.__members__)
    session = block.split("Session state", 1)[1]
    assert set(re.findall(r"`([A-Z_]+)`", session)) == set(bambutools.ServiceState.__members__)


def test_command_names_exist_in_the_library():
    templates = [v for v in vars(bambucommands).values() if isinstance(v, dict) and len(v) == 1]
    real = set()
    for template in templates:
        for root, body in template.items():
            if isinstance(body, dict) and "command" in body:
                real.add((root, body["command"]))
    stated = set()
    for row in _rows(_section("references/protocol.md", "Command names"))[1:]:
        root = row[0].strip("`")
        cell = row[1].split(" (")[0].split(", nodes")[0]
        for command in re.findall(r"[a-z_]+", cell):
            stated.add((root, command))
    assert stated <= real, sorted(stated - real)
    setter = inspect.getsource(bambuprinter.BambuPrinter.light_state.fset)
    for node in ("chamber_light", "chamber_light2", "column_light"):
        assert f"`{node}`" in _text("references/protocol.md")
    assert "chamber_light2" in setter and "column_light" in setter


def test_project_file_fields_are_all_listed():
    block = _section("references/protocol.md", "project_file (start a print)")
    for field in bambucommands.PRINT_3MF_FILE["print"]:
        if field not in ("command", "sequence_id"):
            assert f"`{field}`" in block, field
    source = inspect.getsource(bambuprinter.BambuPrinter.print_3mf_file)
    for field in ("ams_mapping2", "auto_bed_leveling", "extrude_cali_flag", "nozzle_offset_cali"):
        assert f"`{field}`" in block and f'"{field}"' in source, field


def test_bitfields_match_the_parsers():
    name = "references/protocol.md"
    block = _section(name, "Bitfields")
    home, stat, fun = (block.split("`home_flag`:", 1)[1], block.split("`stat` (read", 1)[1],
                       block.split("`fun` (capabilities):", 1)[1])
    home, stat = home.split("`stat` (read", 1)[0], stat.split("`fun` (capabilities):", 1)[0]
    fun = fun.split("`xcam.cfg`", 1)[0]

    def bits(part):
        return {int(r[0]) for r in _rows(part) if r[0].isdigit()}

    printer_src = inspect.getsource(bambuprinter.BambuPrinter._on_message)
    state_src = inspect.getsource(bambustate)
    assert bits(home) == {int(b) for b in re.findall(r"\bflag >>\s*\(?\s*(\d+)", printer_src)}
    assert bits(stat) == {int(b) for b in re.findall(r"\(stat >> (\d+)\)", state_src)}
    assert bits(fun) == {int(b) for b in re.findall(r"\(fun >> (\d+)\)", state_src)}
    xcam = block.split("`xcam.cfg`", 1)[1]
    stated = [int(n) for n in re.findall(r"\b(7|8|10|11|13|14|16|17)\b", xcam)]
    assert sorted(stated) == sorted(int(b) for b in re.findall(r"xcam_cfg >> (\d+)", printer_src)), stated


def test_ports_magic_and_defaults():
    protocol = _text("references/protocol.md")
    ports = {r[0] for r in _rows(_section("references/protocol.md", "Access and ports")) if r[0].isdigit()}
    assert str(bambuconfig.BambuConfig.__dataclass_fields__["mqtt_port"].default) in ports
    assert "990," in inspect.getsource(bambuprinter) and "990" in ports
    assert ":322/" in inspect.getsource(camera_protocol) and "322" in ports
    assert 'sock.bind(("", 2021))' in inspect.getsource(bambudiscovery) and "2021" in ports
    assert inspect.signature(filetunnel.FileTunnel.__init__).parameters["port"].default == 6000 and "6000" in ports
    seconds = inspect.signature(discovery.discover_printers).parameters["timeout_seconds"].default
    assert f"for {seconds} seconds by default" in protocol
    tunnel = _section("references/file-tunnel.md", "Tunnel wire format")
    for magic in (filetunnel._MAGIC_LOGIN, filetunnel._MAGIC_CTRL):
        assert f"0x{magic:08X}" in tunnel, hex(magic)


def test_member_size_limit_matches_the_measurement():
    # Measured on an H2D: 243,560 bytes read back whole, 259,145 bytes and up gave result 14.
    skill_rows = [r for r in _rows(_section("references/file-tunnel.md", "What the tunnel can do (H2D)"))
                  if r[0] == "Read one member of a 3MF"]
    doc = (Path(__file__).resolve().parent / "docs" / "lan-file-tunnel-protocol.md").read_text()
    doc_rows = [line for line in doc.splitlines()
                if line.startswith(("| Read one member of a 3MF |", "| `result 14` on `SUB_FILE` |"))]
    assert len(skill_rows) == 1 and len(doc_rows) == 2
    for text in (skill_rows[0][1], *doc_rows):
        assert "243,560 bytes" in text and "259,145 bytes" in text, text
        assert "uncompressed" in text, text
        assert not re.search(r"\b(250|450|453) ?KB", text), text


def test_camera_model_split():
    tcp = {m.name for m in camera_protocol.TCP_TLS_MODELS}
    assert {n.split("_")[0][:2] for n in tcp} == {"A1", "A2", "P1"}, tcp
    assert "| A1, P1 | camera stream | port 6000 |" in _text("references/file-tunnel.md")


def test_gcode_fan_and_heater_lines():
    block = _section("references/codes-and-enums.md", "Fan numbers in G-code")
    source = inspect.getsource(bambuprinter)
    assert set(re.findall(r"M106 (P\d)", source)) == set(re.findall(r"`(?:M106 )?(P\d)`", block))
    for code in ("M104", "M140"):
        assert code in block and code in source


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
