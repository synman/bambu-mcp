"""The logging this server owes, proven on the real tools, the real setup and the real switch.

Fitted from the shared testing kit: log_reader.py and log_checks.py beside this file are whole copies.
Nothing here touches a printer: no session is started, so every printer name is unknown, and the child
server runs with its start-up replaced.

A red here is fixed in the product. An allowance names its reason, and turns a test red when it stops
being true.

Run directly (no pytest needed):  .venv/bin/python3 test_logging_conformity.py
"""

import contextlib
import copy
import inspect
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp())
os.environ["BAMBU_MCP_LOG_FILE"] = str(TMP / "server.log")
os.environ["BAMBU_MCP_LOG_SWITCH"] = str(TMP / "unused-switch")
os.environ.pop("BAMBU_MCP_LOG_LEVEL", None)

import log_bounds  # noqa: E402
import log_checks  # noqa: E402
import log_reader  # noqa: E402
import logs  # noqa: E402
import sdk  # noqa: E402
import server  # noqa: E402,F401  registers every tool
from test_error_shape import NOT_CALLED, _kwargs  # noqa: E402
from tools import _registry  # noqa: E402

PACKAGE = logs.PACKAGE
LIBRARIES = ("bpm",)  # the one library a switch line may move, as README.md says
# Run by hand or by git, never by the server: what they print is their output. The relay is vendored.
NOT_SERVED = ("bench/", "calibration/", "docs/", "hooks/", "test_", "log_checks.py", "log_reader.py", "log_bounds.py", "gen_docs.py", "make.py",
              "run_tests.py", "smoke_test.py", "thermal_snapshot_monitor.py", "camera/mse_relay_server.py")
FILES = [f for f in log_reader.python_files(ROOT) if not f.startswith(NOT_SERVED)]
# "path name" of a handler that swallows an error with no line: the reason it owes none.
SILENT_BY_DESIGN = {
    "log_switch.py handleError": "it is the report of a log line that could not be written: a line from there loops",
    "logs.py sweep": "it runs inside the log handler, under its lock: a file it cannot delete is tried at the next sweep",
    "camera/mjpeg_server.py start": "the wait for the port retries every 50 ms: a line per pass floods the log",
    "camera/mse_relay.py start": "the wait for the relay's port retries in a tight loop: a line per pass floods the log",
    "sdk.py <module>": "the SDK version fallback runs at import, before logging is set up",
}
# These open a window, scan a network or change this machine: a test never calls them.
OPENS_SOMETHING = {"open_charts", "open_job_state", "open_plate_layout", "open_plate_viewer", "view_stream",
                   "truncate_log"}


def _all_tools(*planted, only=None):
    """Call every tool that is safe with no printer, each with *planted* in all its text arguments."""
    for text in planted:
        for fn in _registry.registered_tools():
            if fn.__name__ in NOT_CALLED | OPENS_SOMETHING:
                continue
            arguments = _kwargs(fn)
            for name, p in inspect.signature(fn, eval_str=True).parameters.items():
                if "str" in str(p.annotation) and (only is None or name in only):
                    arguments[name] = text
            with contextlib.suppress(Exception):  # its answer is another test's matter
                sdk.published(fn, read_only=_registry.ANNOTATIONS[fn.__name__][1])(**arguments)


@contextlib.contextmanager
def _logging_set_up(now=None):
    """The server's own setup on a fresh root logger, with its switch on a file of its own."""
    folder = Path(tempfile.mkdtemp())
    was, bpm = logs.switch, logging.getLogger("bpm").level
    logs.switch = copy.copy(was)  # as the server builds it, on another file and with no wait between looks
    logs.switch.path, logs.switch.interval = folder / "switch", 0
    logs.switch.clock = (lambda: now[0]) if now else time.time
    try:
        with log_checks.fresh_root():
            logs.start(folder / "server.log")
            yield folder / "switch"
    finally:
        logs.switch = was
        logging.getLogger("bpm").setLevel(bpm)


# ── Read from disk ─────────────────────────────────────────────────────────────

def test_the_reader_saw_the_server():
    assert len(FILES) >= 40 and "server.py" in FILES and "tools/files.py" in FILES, FILES


def test_no_log_call_builds_its_text_early():
    """An f-string in a log call is paid for even when the level is off."""
    found = log_reader.eager_log_calls(ROOT, FILES)
    assert found == [], f"{len(found)} f-string log calls: {found}"


def test_nothing_turns_logging_off():
    assert log_reader.disable_calls(ROOT, FILES) + log_reader.propagate_off(ROOT, FILES) == []


def test_no_error_is_swallowed_without_a_line():
    found = {f"{x.split(':')[0]} {x.split(' ', 1)[1]}" for x in log_reader.unlogged_handlers(ROOT, FILES)}
    assert found == set(SILENT_BY_DESIGN), f"{len(found - set(SILENT_BY_DESIGN))} to fix or name with a reason: " \
                                           f"{sorted(found - set(SILENT_BY_DESIGN))}"


def test_no_log_file_grows_for_ever():
    """Each file the server appends to is rotated at a size, keeps a set number and drops old ones."""
    found = log_reader.unbounded_sinks(ROOT, FILES)
    assert found == [], f"appended to with no bound: {found}"


# ── What a line may hold ───────────────────────────────────────────────────────

def test_no_access_code_or_serial_reaches_a_line_at_debug():
    named = {"access_code", "serial", "serial_number", "ip_address", "hostname", "ip"}
    with _logging_set_up():
        log_checks.no_canary(lambda values: _all_tools(*values, only=named), PACKAGE)


def test_an_argument_cannot_forge_a_log_line():
    with _logging_set_up():
        log_checks.one_record_per_input(_all_tools, PACKAGE)


def test_nothing_leaks_when_a_line_cannot_be_written():
    """A full disk makes logging report the line itself, with its values, on stderr."""
    def run(values):
        try:
            raise RuntimeError(values[0])
        except RuntimeError as exc:
            logging.getLogger("bambu_mcp.calls").error("tool failed (%s)", type(exc).__name__)

    with _logging_set_up():
        log_checks.no_canary_on_sink_failure(run, logger_name=PACKAGE)


def test_a_full_disk_does_not_fail_a_tool():
    with _logging_set_up():
        log_checks.survives_broken_sink(lambda: _all_tools("plain"), PACKAGE)


# ── The switch ─────────────────────────────────────────────────────────────────

def test_a_tool_call_follows_the_switch():
    with _logging_set_up() as path:
        log_checks.flips_without_restart(logs.check, path, PACKAGE, poke=lambda: _all_tools("plain"))


def test_no_switch_value_silences_a_warning_or_an_error():
    with _logging_set_up() as path:
        log_checks.never_silences_errors(logs.check, path, PACKAGE)


def test_a_bare_line_moves_no_library():
    with _logging_set_up() as path:
        log_checks.bare_debug_stays_in_the_package(logs.check, path, PACKAGE)


def test_a_line_cannot_move_a_library_the_readme_does_not_name():
    with _logging_set_up() as path:
        log_checks.refuses_an_unlisted_logger(logs.check, path, PACKAGE, LIBRARIES)


def test_a_raised_level_ends_by_itself():
    now = [time.time()]
    with _logging_set_up(now) as path:
        def advance(seconds):
            now[0] += seconds
        log_checks.reverts_by_itself(logs.check, path, advance, PACKAGE, clock=lambda: now[0])


# The real main() with no printer session. stderr holds warnings only, so the child's log file is read.
_CHILD = """
import sys
sys.path.insert(0, {root!r})
sys.argv = ["server.py", "--transport", "stdio"]
import server
server._startup = server._shutdown = lambda: None
server.main()
"""
_HELLO = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
]


def test_a_running_server_flips_from_outside_and_keeps_stdout_clean():
    folder = Path(tempfile.mkdtemp())
    path, log_file = folder / "switch", folder / "server.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("BAMBU_")}
    env |= {"BAMBU_MCP_LOG_FILE": str(log_file), "BAMBU_MCP_LOG_SWITCH": str(path), "HOME": str(folder)}
    child = subprocess.Popen([sys.executable, "-c", _CHILD.format(root=str(ROOT))], env=env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def say(*messages):
        child.stdin.write("".join(json.dumps(m) + "\n" for m in messages))
        child.stdin.flush()

    def new_lines(number):
        """One real tool call: the log lines it added. stdout must hold its answer and nothing else."""
        before = len(log_file.read_text())
        say({"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {
            "name": "get_ams_status", "arguments": {"name": "nope"}}})
        assert json.loads(child.stdout.readline())["id"] == number
        return log_file.read_text()[before:]

    try:
        say(*_HELLO)
        assert json.loads(child.stdout.readline())["id"] == 1
        assert " DEBUG " not in new_lines(2)
        path.write_text("DEBUG\n")
        time.sleep(1.1)  # the server looks at most once a second
        assert " DEBUG " in new_lines(3)
        path.unlink()
        time.sleep(1.1)
        said = new_lines(4)
        assert " DEBUG " not in said and "bambu_mcp.calls: tool get_ams_status" in said, said
    finally:
        child.kill()
        child.communicate()


# ── The file a job sends the server's streams into ─────────────────────────────

# Each job file named here sends the server's stdout and stderr into a file. A hidden folder other than
# `.github/` is each machine's own and is in no clone, so a job file there is not read.
STREAM_JOBS = ("bambu-mcp-daemon.sh",)


def test_every_job_file_that_sends_a_stream_to_a_file_is_checked():
    found = {redirect.where.split(":")[0] for redirect in log_reader.job_redirects(ROOT)}
    own = {name for name in found if name.startswith(".") and not name.startswith(".github/")}
    assert sorted(found - own) == sorted(STREAM_JOBS)


def test_the_file_the_daemon_sends_its_streams_into_stays_bounded():
    """bambu-mcp-daemon.sh appends the server's stdout and stderr to bambu-mcp.log beside the script.

    server.py logs to that same file when BAMBU_MCP_LOG_FILE is not set. So one file is both here: the
    daemon's open stream and the server's log file. Each run is the real main() with no printer session:
    it starts, logs, finds its input closed and ends.
    """
    script, entry = (ROOT / "bambu-mcp-daemon.sh").read_text(), (ROOT / "server.py").read_text()
    assert 'LOG_FILE="$SCRIPT_DIR/bambu-mcp.log"' in script and '>> "$LOG_FILE" 2>&1' in script, \
        "the daemon's stream file is no longer bambu-mcp.log beside the script: start the server here as the script now does"
    assert 'Path(__file__).parent / "bambu-mcp.log"' in entry, \
        "the server's own log file is no longer bambu-mcp.log beside server.py: name the two files here as they now are"
    cap, kept = 4096, 1
    folder = Path(tempfile.mkdtemp())
    (folder / "stream").mkdir()  # a folder of its own: the check counts every file beside the log
    path = folder / "stream" / "bambu-mcp.log"
    env = log_checks.Env({**{k: v for k, v in os.environ.items() if not k.startswith("BAMBU_")},
                          "BAMBU_MCP_LOG_FILE": str(path), "BAMBU_MCP_LOG_SWITCH": str(folder / "switch"),
                          "HOME": str(folder), "BAMBU_MCP_LOG_MAX_BYTES": str(cap), "BAMBU_MCP_LOG_KEEP": str(kept),
                          "BAMBU_MCP_LOG_MAX_DAYS": "1"})
    began, runs = time.monotonic(), []

    def start(stream):
        runs.append(1)
        done = subprocess.run([sys.executable, "-c", _CHILD.format(root=str(ROOT))], env=env,
                              stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, timeout=60)
        assert done.returncode == 0, f"the server ended {done.returncode}"

    try:
        # parts=2: each run is a new process, and two parts reach the cap in the fewest runs.
        log_bounds.stream_stays_bounded(start, path, cap, kept=kept, parts=2)
    finally:
        logging.getLogger("tests.conformity").debug("daemon stream check: %d runs of the real main in %.2f s",
                                                    len(runs), time.monotonic() - began)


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
