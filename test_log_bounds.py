"""The log file stays bounded: a size, a kept count and an age, each proven on the server's own handler.

log_bounds.py beside this file is a whole copy from the shared testing kit. Nothing here touches a printer.

Run directly (no pytest needed):  .venv/bin/python3 test_log_bounds.py
"""

import gzip
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ["BAMBU_MCP_LOG_SWITCH"] = str(Path(tempfile.mkdtemp()) / "unused-switch")

import log_bounds  # noqa: E402
import log_checks  # noqa: E402
import logs  # noqa: E402

MAX_BYTES, KEEP, MAX_DAYS = 4096, 3, 3


class _Writer:
    """The server's own file handler on a folder of its own, under a logger of the package."""

    def __init__(self):
        self.folder = Path(tempfile.mkdtemp()) / "logs"
        self.folder.mkdir()
        self.now = [time.time()]
        self.log = logging.getLogger(f"{logs.PACKAGE}.bounds_test.{id(self)}")
        self.log.setLevel(logging.DEBUG)
        self.log.propagate = False
        self.handler = None
        self.start()

    def start(self):
        if self.handler:
            self.log.removeHandler(self.handler)
            self.handler.close()
        self.handler = logs.BoundedFile(self.folder / "server.log", maxBytes=MAX_BYTES, backupCount=KEEP,
                                        max_days=MAX_DAYS, clock=lambda: self.now[0])
        self.handler.setFormatter(logs.OneLine("%(message)s"))
        self.log.addHandler(self.handler)

    def write(self, lines):
        for line in lines:
            self.log.debug("%s", line)

    def fill(self):
        self.write(["x" * 100] * (MAX_BYTES // 100 * (KEEP + 2)))

    def tick(self):
        self.now[0] += 86400
        self.write(["a day later"])

    def close(self):
        self.log.removeHandler(self.handler)
        self.handler.close()


def test_the_log_folder_stays_under_its_bound():
    w = _Writer()
    try:
        log_bounds.stays_bounded(w.write, w.folder, MAX_BYTES, KEEP)
    finally:
        w.close()


def test_old_files_are_gzipped_and_still_readable():
    w = _Writer()
    try:
        w.fill()
        old = sorted(p.name for p in w.folder.iterdir() if p.name != "server.log")
        assert old == [f"server.log.{n}.gz" for n in range(1, KEEP + 1)], old
        assert gzip.open(w.folder / "server.log.1.gz", "rt").readline() == "x" * 100 + "\n"
    finally:
        w.close()


def test_a_file_past_the_age_is_deleted_at_start_at_rotation_and_once_a_day():
    w = _Writer()
    try:
        log_bounds.ages_out(w.start, w.folder, MAX_DAYS, current="server.log", fill=w.fill,
                            rotate=lambda: w.handler.doRollover(), tick=w.tick)
    finally:
        w.close()


def test_a_bad_setting_gives_the_default_and_one_warning():
    for setting, default in logs.BOUNDS.items():
        log_bounds.refuses_bad_values(lambda s=setting: logs.bound(s), setting, default, logger_name=logs.PACKAGE)


def test_the_server_starts_with_the_bounded_handler_and_its_settings():
    folder = Path(tempfile.mkdtemp())
    was = {k: os.environ.get(k) for k in logs.BOUNDS}
    os.environ |= {"BAMBU_MCP_LOG_MAX_BYTES": "5000", "BAMBU_MCP_LOG_KEEP": "2", "BAMBU_MCP_LOG_MAX_DAYS": "9"}
    bpm = logging.getLogger("bpm").level
    try:
        with log_checks.fresh_root():
            logs.start(folder / "server.log")
            files = [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]
            assert len(files) == 1 and isinstance(files[0], logs.BoundedFile), files
            assert (files[0].maxBytes, files[0].backupCount, files[0].max_days) == (5000, 2, 9)
            files[0].close()
    finally:
        logging.getLogger("bpm").setLevel(bpm)
        for k, v in was.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_the_bounds_are_named_in_the_readme_and_the_guide():
    for doc in ("README.md", "docs/operators-guide.md"):
        text = (ROOT / doc).read_text()
        for setting, default in logs.BOUNDS.items():
            assert setting in text, f"{doc} does not name {setting}"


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
