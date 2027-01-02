#!/usr/bin/env python3
"""Run every ``test_*.py`` in this folder, several files at once, and end with one pass and fail line.

    .venv/bin/python3 run_tests.py                  every file
    .venv/bin/python3 run_tests.py test_version.py  the files named
    .venv/bin/python3 run_tests.py -j 1 -v          one at a time, with the time of each test

Each file runs in its own process, so no file sees another's patched modules. A test that runs past the
limit has the stacks of all its threads printed, its file is stopped, and that counts as a failure. So does a
file that ends before its last test, or never ends. ``smoke_test.py`` talks to a real printer and is never run here.
"""
from __future__ import annotations

import argparse
import faulthandler
import importlib.util
import json
import os
import random
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIMIT_S = 120
MARK = "run_tests: "
# The servers under test take the first free port of a pool. Two files that share a pool can pick the same port in
# the moment between the check and the bind, so each file gets a pool of its own.
POOL_FIRST, POOL_LAST, POOL_SIZE = 49152, 65535, 60


def _run_one(path: Path, limit: float) -> int:
    """In the child: run each ``test_*`` function of one file and print a marked line for each."""
    sys.path.insert(0, str(path.parent))
    faulthandler.dump_traceback_later(limit, exit=True)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    tests = [(n, f) for n, f in sorted(vars(module).items()) if n.startswith("test_") and callable(f)]
    print(MARK + json.dumps({"planned": len(tests)}), flush=True)
    failed = 0
    for name, test in tests:
        faulthandler.dump_traceback_later(limit, exit=True)  # starts the clock again for this test
        began = time.perf_counter()
        try:
            test()
            ok = True
        except (Exception, SystemExit):
            ok = False
            failed += 1
            traceback.print_exc()
        print("\n" + MARK + json.dumps({"test": name, "ok": ok, "s": round(time.perf_counter() - began, 2)}), flush=True)
    faulthandler.dump_traceback_later(limit, exit=True)  # a thread that never ends must not hold the file open
    return 1 if failed or not tests else 0


def _font_cache() -> dict[str, str]:
    """Where matplotlib keeps its font list, made here once if it is missing.

    A test that starts a server in an empty home folder would else make the list again: on a busy Mac that scan
    alone ran past the 60 s the test gives the server.
    """
    found = subprocess.run([sys.executable, "-c", "import matplotlib as m, matplotlib.font_manager; print(m.get_cachedir())"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if found.returncode:
        print(f"no shared font list: {found.stderr.strip().splitlines()[-1:]}")
        return {}
    return {"MPLCONFIGDIR": found.stdout.strip()}


def _run_file(path: Path, limit: float, slot: int, shared: dict[str, str]) -> dict:
    """In the parent: run one file in a child and read its marked lines."""
    first = POOL_FIRST + slot % ((POOL_LAST - POOL_FIRST + 1) // POOL_SIZE) * POOL_SIZE
    ports = {"BAMBU_PORT_POOL_START": str(first), "BAMBU_PORT_POOL_END": str(first + POOL_SIZE - 1)}
    began = time.perf_counter()
    child = subprocess.run([sys.executable, __file__, "--one", str(path), "--limit", str(limit)], cwd=path.parent,
                           env={**os.environ, **shared, **ports},
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, errors="replace")
    rows = [json.loads(line[len(MARK):]) for line in child.stdout.splitlines() if line.startswith(MARK)]
    tests = [r for r in rows if "test" in r]
    planned = next((r["planned"] for r in rows if "planned" in r), 0)
    passed = sum(r["ok"] for r in tests)
    failed = max(planned, len(tests)) - passed  # a test the file never reached did not pass
    if child.returncode and not failed:
        failed = 1
    return {"file": path.name, "passed": passed, "failed": failed, "tests": tests, "out": child.stdout,
            "s": time.perf_counter() - began, "code": child.returncode}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the test files of this folder.")
    ap.add_argument("files", nargs="*", help="test files to run (default: every test_*.py here)")
    ap.add_argument("-j", "--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 2) // 2)), help="files at once")
    ap.add_argument("-v", "--verbose", action="store_true", help="print the time of each test")
    ap.add_argument("--limit", type=float, default=LIMIT_S, help=f"seconds one test may take (default {LIMIT_S})")
    ap.add_argument("--one", type=Path, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.one:
        return _run_one(args.one, args.limit)

    paths = [Path(f).resolve() for f in args.files] or list(HERE.glob("test_*.py"))
    missing = [str(p) for p in paths if not p.is_file()]
    if missing or not paths:
        ap.error(f"no such test file: {', '.join(missing) or 'none found'}")
    paths.sort(key=lambda p: -p.stat().st_size)  # the largest first, so it does not run alone at the end
    began = time.perf_counter()
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        first, shared = random.randrange(1000), _font_cache()  # another run on this host starts at another pool
        done = list(pool.map(lambda job: _run_file(job[1], args.limit, first + job[0], shared), enumerate(paths)))
    for one in sorted(done, key=lambda d: d["s"]):
        print(f"{one['s']:6.1f} s  {one['passed']:4d} passed  {one['failed']:3d} failed  {one['file']}")
        if args.verbose:
            for test in sorted(one["tests"], key=lambda t: t["s"]):
                print(f"          {test['s']:6.2f} s  {test['test']}")
    for one in done:
        if one["failed"]:
            print(f"\n===== {one['file']}, exit code {one['code']}\n{one['out']}")
            names = [t["test"] for t in one["tests"] if not t["ok"]]
            print(f"FAILED {one['file']}: {', '.join(names) or 'stopped before its last test'}")
    passed, failed = sum(d["passed"] for d in done), sum(d["failed"] for d in done)
    print(f"\n{len(done)} files, {args.jobs} at once, {time.perf_counter() - began:.1f} s")
    print(f"✅ {passed} passed  |  ❌ {failed} failed")
    return 1 if failed or not passed else 0


if __name__ == "__main__":
    sys.exit(main())
