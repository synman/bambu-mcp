"""The one logging setup of the server, and its live level switch.

Every module's logger sits under PACKAGE. The root logger stays at WARNING, so libraries are quiet.
The package level comes from BAMBU_MCP_LOG_LEVEL at start (DEBUG, INFO or WARNING, default INFO) and
from the switch file named by BAMBU_MCP_LOG_SWITCH while the server runs. See log_switch.py.

The log file is bounded. It rotates at BAMBU_MCP_LOG_MAX_BYTES, keeps BAMBU_MCP_LOG_KEEP gzipped
old files, and deletes an old file after BAMBU_MCP_LOG_MAX_DAYS days.

No line may hold an access code, a printer serial or a camera url.
"""

from __future__ import annotations

import gzip
import logging
import logging.handlers
import os
import shutil
import time
from pathlib import Path

from log_switch import ALLOWED, SafeStreamHandler, Switch

PACKAGE = "bambu_mcp"
FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

# The switch file sits beside the server's other state unless BAMBU_MCP_LOG_SWITCH names another path.
# bpm is the one library a switch line may move.
switch = Switch("BAMBU_MCP", package=PACKAGE, libraries=("bpm",),
                path=os.environ.get("BAMBU_MCP_LOG_SWITCH") or Path.home() / ".bambu-mcp" / "log-switch")
log = logging.getLogger(f"{PACKAGE}.logs")


# The bound of the log file: setting name to its default.
BOUNDS = {"BAMBU_MCP_LOG_MAX_BYTES": 10 * 1024 * 1024, "BAMBU_MCP_LOG_KEEP": 5, "BAMBU_MCP_LOG_MAX_DAYS": 14}
_DAY = 86400


def bound(setting: str) -> int:
    """The whole number above 0 that the environment gives for a bound, else its default and one WARNING."""
    default = BOUNDS[setting]
    raw = os.environ.get(setting)
    if raw is None or raw.strip() == "":
        return default
    text = raw.strip()
    if text.isascii() and text.isdigit() and int(text) > 0:
        return int(text)
    log.warning("%s must be a whole number above 0, using the default %s", setting, default)
    return default


class OneLine(logging.Formatter):
    """One record is one line: a line break in an argument is written as text, so it cannot forge a line."""

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace("\r", "\\r").replace("\n", "\\n")


class BoundedFile(logging.handlers.RotatingFileHandler):
    """The log file: rotated at a size, old files gzipped, a set number kept, none kept past an age."""

    handleError = SafeStreamHandler.handleError  # a line that cannot be written never prints its values

    def __init__(self, filename, *, maxBytes: int, backupCount: int, max_days: int, clock=time.time):
        super().__init__(filename, maxBytes=maxBytes, backupCount=backupCount, encoding="utf-8")
        self.max_days = max_days
        self.clock = clock
        self.namer = lambda name: name + ".gz"
        self.rotator = self._pack
        self._swept = 0.0
        self.sweep()

    @staticmethod
    def _pack(source: str, dest: str) -> None:
        """Copy, then empty. A supervisor may append the server's streams to this same file: if the file
        were removed, its stream would go on filling a file with no name."""
        with open(source, "rb") as plain, gzip.open(dest, "wb") as packed:
            shutil.copyfileobj(plain, packed)
        os.truncate(source, 0)

    def sweep(self) -> None:
        """Delete every rotated file older than max_days. The live file is never touched."""
        now = self.clock()
        self._swept = now
        live = Path(self.baseFilename)
        for old in live.parent.glob(live.name + ".*"):
            try:
                if old.is_file() and not old.is_symlink() and old.stat().st_mtime < now - self.max_days * _DAY:
                    old.unlink()
            except OSError:  # a file that is gone or locked is tried again at the next sweep
                continue

    def doRollover(self) -> None:
        super().doRollover()
        self.sweep()

    def emit(self, record: logging.LogRecord) -> None:
        if self.clock() - self._swept >= _DAY:  # a quiet server still drops old files, once a day
            self.sweep()
        super().emit(record)


def start(log_file: Path) -> None:
    """Send every line to log_file, and WARNING and above to stderr. Call once per process."""
    root = logging.getLogger()
    # stderr stays at WARNING whatever the level is, so a stdio client's pipe never fills
    to_stderr = SafeStreamHandler()
    to_stderr.setLevel(logging.WARNING)
    to_stderr.setFormatter(OneLine("%(levelname)s %(name)s: %(message)s"))
    root.addHandler(to_stderr)
    to_file = BoundedFile(log_file, maxBytes=bound("BAMBU_MCP_LOG_MAX_BYTES"),
                          backupCount=bound("BAMBU_MCP_LOG_KEEP"), max_days=bound("BAMBU_MCP_LOG_MAX_DAYS"))
    to_file.setFormatter(OneLine(FORMAT, datefmt="%Y-%m-%dT%H:%M:%S"))
    root.addHandler(to_file)
    logging.getLogger("bpm").setLevel(logging.ERROR)
    switch.start()


def check() -> None:
    """Read the switch file if it changed. Cheap enough for every tool call and request."""
    switch.check()


def level() -> str:
    return logging.getLevelName(logging.getLogger(PACKAGE).level)


def set_level(level_name: str, bpm_level_name: str | None = None) -> str:
    """Set the package level now (DEBUG, INFO or WARNING) and, when given, the bpm library's level.

    It lasts until the next restart or the next change of the switch file. It never moves the root.
    """
    wanted = level_name.upper()
    if wanted not in ALLOWED:
        raise ValueError(f"level must be one of {', '.join(ALLOWED)}, got {level_name!r}")
    bpm = None
    if bpm_level_name is not None:
        bpm = getattr(logging, bpm_level_name.upper(), None)
        if not isinstance(bpm, int):
            raise ValueError(f"Unknown bpm log level: {bpm_level_name!r}")
    logging.getLogger(PACKAGE).setLevel(wanted)
    if bpm is not None:
        logging.getLogger("bpm").setLevel(bpm)
    log.warning("log level set by request now=%s bpm=%s", wanted, logging.getLevelName(logging.getLogger("bpm").level))
    return wanted
