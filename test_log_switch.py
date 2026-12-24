"""The live log level switch: settings, flip, revert, and what it may never do."""

import logging
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
tmp = Path(tempfile.mkdtemp())
os.environ["BAMBU_MCP_LOG_SWITCH"] = str(tmp / "switch")
os.environ.pop("BAMBU_MCP_LOG_LEVEL", None)

import log_switch  # noqa: E402
import logs  # noqa: E402

PKG = logging.getLogger(logs.PACKAGE)


def _fresh(now):
    sw = log_switch.Switch("BAMBU_MCP", package=logs.PACKAGE, clock=lambda: now[0], interval=0)
    logging.getLogger().setLevel(logging.WARNING)
    PKG.setLevel(sw.default)
    return sw


def test_the_settings_are_named_in_the_readme_and_the_guide():
    for doc in ("README.md", "docs/operators-guide.md", "CLAUDE.md"):
        text = (ROOT / doc).read_text()
        assert "BAMBU_MCP_LOG_LEVEL" in text and "BAMBU_MCP_LOG_SWITCH" in text, doc


def test_the_switch_reads_its_path_and_package_from_this_server():
    assert logs.switch.path == tmp / "switch" and logs.switch.package == "bambu_mcp"
    assert logs.switch.default == "INFO"


def test_debug_flips_on_and_off_with_no_restart_and_the_root_never_moves():
    now = [1000.0]
    sw = _fresh(now)
    sw.path.write_text("DEBUG\n")
    os.utime(sw.path, (now[0], now[0]))
    sw.check()
    assert PKG.level == logging.DEBUG and logging.getLogger().level == logging.WARNING
    sw.path.unlink()
    sw.check()
    assert PKG.level == logging.INFO


def test_a_raised_level_ends_by_itself():
    now = [5000.0]
    sw = _fresh(now)
    sw.path.write_text("DEBUG\n")
    os.utime(sw.path, (now[0], now[0]))
    sw.check()
    assert PKG.level == logging.DEBUG
    now[0] += 61 * 60
    sw.check()
    assert PKG.level == logging.INFO
    sw.path.unlink()


def test_the_switch_and_the_route_refuse_to_hide_warnings():
    now = [9000.0]
    sw = _fresh(now)
    sw.path.write_text("ERROR\n")
    os.utime(sw.path, (now[0], now[0]))
    sw.check()
    assert PKG.level == logging.INFO
    sw.path.unlink()
    for bad in ("ERROR", "CRITICAL", "nope"):
        try:
            logs.set_level(bad)
        except ValueError:
            continue
        raise AssertionError(f"set_level took {bad}")
    assert logs.set_level("debug", "warning") == "DEBUG"
    assert PKG.level == logging.DEBUG and logging.getLogger("bpm").level == logging.WARNING
    logs.set_level("INFO", "ERROR")


def test_every_module_logger_sits_under_the_package():
    import re
    bad = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith((".venv", "test_", "calibration/", "hooks/", "docs/")) or "/test_" in rel:
            continue
        if rel in ("log_switch.py", "log_checks.py", "log_reader.py", "log_bounds.py",
                   "camera/mse_relay_server.py",
                   "thermal_snapshot_monitor.py", "smoke_test.py"):
            continue  # the copied switch and checks, the vendored relay and two scripts keep their own names
        for name in re.findall(r"getLogger\(([^)]*)\)", path.read_text()):
            if name and not name.startswith(('"bambu_mcp', 'f"{PACKAGE}', "PACKAGE", "logs.PACKAGE", "self.package",
                                             "name")) and name not in ('"bpm"', '"werkzeug"',
                                                                       '"mcp.server.mcpserver.server"'):
                bad.append(f"{rel}: getLogger({name})")
    assert bad == [], bad


def test_no_line_logs_a_serial():
    import re
    hits = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith((".venv", "test_", "calibration/")) or rel == "camera/mse_relay_server.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if not re.search(r"\blog(ger)?\.\w+\(", line):
                continue
            serial = "serial=%" in line and "bool(serial)" not in line  # a yes or no is not the serial
            code = "access_code=%" in line and '"<redacted>" if' not in line  # says only whether it changed
            if serial or code or re.search(r"rtsps://[^<\"]*%s:%s", line):
                hits.append(f"{rel}:{n}")
    assert hits == [], hits


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    raise SystemExit(1 if failed else 0)
