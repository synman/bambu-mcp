"""The one logging setup of the server, and its live level switch.

Every module's logger sits under PACKAGE. The root logger stays at WARNING, so libraries are quiet.
The package level comes from BAMBU_MCP_LOG_LEVEL at start (DEBUG, INFO or WARNING, default INFO) and
from the switch file named by BAMBU_MCP_LOG_SWITCH while the server runs. See log_switch.py.

No line may hold an access code, a printer serial or a camera url.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from log_switch import ALLOWED, Switch

PACKAGE = "bambu_mcp"
FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

# The switch file sits beside the server's other state unless BAMBU_MCP_LOG_SWITCH names another path.
switch = Switch("BAMBU_MCP", package=PACKAGE,
                path=os.environ.get("BAMBU_MCP_LOG_SWITCH") or Path.home() / ".bambu-mcp" / "log-switch")
log = logging.getLogger(f"{PACKAGE}.logs")


def start(log_file: Path) -> None:
    """Send every line to log_file, and WARNING and above to stderr. Call once per process."""
    root = logging.getLogger()
    to_file = logging.FileHandler(log_file, encoding="utf-8")
    to_file.setFormatter(logging.Formatter(FORMAT, datefmt="%Y-%m-%dT%H:%M:%S"))
    # stderr stays at WARNING whatever the level is, so a stdio client's pipe never fills
    to_stderr = logging.StreamHandler()
    to_stderr.setLevel(logging.WARNING)
    to_stderr.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root.addHandler(to_file)
    root.addHandler(to_stderr)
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
