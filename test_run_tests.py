"""Checks for run_tests.py, the runner of these files: a red, a hang and a file cut short must each count.

Run directly (no pytest needed):  .venv/bin/python3 test_run_tests.py
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
GOOD = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"


def _run(source: str, *flags: str) -> tuple[int, str, str]:
    """Runs one made-up test file. Returns the exit code, the last line and all the output."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "test_made_up.py"
        path.write_text(source, encoding="utf-8")
        ran = subprocess.run([sys.executable, str(ROOT / "run_tests.py"), str(path), *flags], capture_output=True,
                             text=True, timeout=60)
    return ran.returncode, ran.stdout.rstrip().splitlines()[-1], ran.stdout


def test_a_green_file_counts_each_test_and_exits_0():
    code, last, _ = _run(GOOD)
    assert (code, last) == (0, "✅ 2 passed  |  ❌ 0 failed"), (code, last)


def test_a_failing_test_is_counted_and_named():
    code, last, out = _run(GOOD + "\n\ndef test_c():\n    assert 1 == 2, 'made-up reason'\n")
    assert (code, last) == (1, "✅ 2 passed  |  ❌ 1 failed"), (code, last)
    assert "made-up reason" in out and "FAILED test_made_up.py: test_c" in out, out


def test_a_test_that_calls_exit_is_a_failure():
    code, last, _ = _run("import sys\n" + GOOD + "\n\ndef test_c():\n    sys.exit(0)\n")
    assert (code, last) == (1, "✅ 2 passed  |  ❌ 1 failed"), (code, last)


def test_a_file_that_ends_early_fails_for_every_test_it_never_reached():
    code, last, _ = _run("import os\n" + GOOD.replace("def test_b():\n    pass", "def test_b():\n    os._exit(0)"))
    assert (code, last) == (1, "✅ 1 passed  |  ❌ 1 failed"), (code, last)


def test_a_hang_is_stopped_at_the_limit_and_shows_where_it_was():
    code, last, out = _run(GOOD + "\n\ndef test_c():\n    __import__('threading').Event().wait()\n", "--limit", "1")
    assert (code, last) == (1, "✅ 2 passed  |  ❌ 1 failed"), (code, last)
    assert "Timeout" in out and "in test_c" in out, out


def test_a_thread_left_running_at_the_end_is_a_failure():
    code, last, _ = _run("import threading\n" + GOOD.replace(
        "def test_b():\n    pass", "def test_b():\n    threading.Thread(target=threading.Event().wait).start()"),
        "--limit", "1")
    assert (code, last) == (1, "✅ 2 passed  |  ❌ 1 failed"), (code, last)


def test_a_file_that_does_not_load_or_holds_no_test_is_a_failure():
    for source in ("import no_such_module_here\n", "x = 1\n"):
        code, last, _ = _run(source)
        assert (code, last) == (1, "✅ 0 passed  |  ❌ 1 failed"), (source, code, last)


def test_every_file_is_given_one_font_list_that_exists():
    code, last, out = _run("import glob, os\n\n\ndef test_a():\n"
                           "    assert glob.glob(os.environ['MPLCONFIGDIR'] + '/fontlist-*.json')\n")
    assert (code, last) == (0, "✅ 1 passed  |  ❌ 0 failed"), out


HANDS_OVER = """

if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
"""


def test_a_file_that_hands_itself_to_the_runner_is_red_when_a_test_is():
    for extra, want in (("", 0), ("\n\ndef test_c():\n    assert False\n", 1)):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test_made_up.py"
            path.write_text(GOOD + extra + HANDS_OVER, encoding="utf-8")
            ran = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, timeout=60,
                                 env={**os.environ, "PYTHONPATH": str(ROOT)})
        assert ran.returncode == want and "✅ 2 passed" in ran.stdout, (extra, ran)


def _runs_itself(source: str) -> bool:
    """Whether a test file ends in a main block that runs something and can end red."""
    last = ast.parse(source).body[-1]
    if not (isinstance(last, ast.If) and ast.unparse(last.test) == "__name__ == '__main__'"):
        return False
    traps = any(isinstance(node, ast.Try) for node in ast.walk(last))
    return any(isinstance(node, ast.Call) for node in ast.walk(last)) and (not traps or "xit(" in ast.unparse(last))


def test_every_test_file_runs_its_tests_when_it_is_run_directly():
    assert not _runs_itself(GOOD) and _runs_itself(GOOD + HANDS_OVER)
    files = sorted(ROOT.glob("test_*.py"))
    assert len(files) > 70, len(files)
    silent = [p.name for p in files if not _runs_itself(p.read_text(encoding="utf-8"))]
    assert silent == [], f"run directly, these pass without running a test: {silent}"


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
