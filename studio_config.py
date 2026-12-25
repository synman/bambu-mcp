"""
studio_config.py — the printer access codes Bambu Studio has saved on this computer.

Bambu Studio keeps the LAN access code of each printer it has connected to in its settings
file (BambuStudio.conf: JSON followed by a "# MD5 checksum" line), keyed by printer serial,
under "access_code" (reported by the printer) and "user_access_code" (typed by the user).
OrcaSlicer is a fork with the same layout. Reading the code from there lets add_printer set
a printer up without anyone typing the code into a chat.

Only add_printer consumes ``lookup``. No tool returns a code to an MCP client: discovery
reports ``saved_serials`` membership as a boolean and nothing more.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path

log = logging.getLogger("bambu_mcp." + __name__)

_APPS = ("BambuStudio", "OrcaSlicer")
_SECTIONS = ("access_code", "user_access_code")  # later wins: a code the user typed is the newer one
# Access codes are 8 letters or digits. Anything else (an encoded or truncated value) is unusable.
_CODE_RE = re.compile(r"[0-9A-Za-z]{6,12}")


def candidate_paths() -> list[Path]:
    """Where the settings files live for this user on this platform; they need not exist."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        root = Path(xdg) if xdg else Path.home() / ".config"
    return [root / app / f"{app}.conf" for app in _APPS]


def _read(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    data = json.loads(body)
    return data if isinstance(data, dict) else {}


def saved_codes(paths: list[Path] | None = None) -> dict[str, str]:
    """``{SERIAL: access_code}`` from every settings file that can be read. Never log the result."""
    codes: dict[str, str] = {}
    for path in candidate_paths() if paths is None else paths:
        try:
            data = _read(Path(path))
        except FileNotFoundError:
            log.debug("saved_codes: no settings file at %s", path)
            continue
        except (OSError, ValueError) as e:
            log.warning("saved_codes: %s is unreadable: %s", path, e)
            continue
        for section in _SECTIONS:
            entries = data.get(section)
            if not isinstance(entries, dict):
                continue
            for serial, code in entries.items():
                if isinstance(code, str) and _CODE_RE.fullmatch(code.strip()):
                    codes[str(serial).strip().upper()] = code.strip()
    return codes


def saved_serials(paths: list[Path] | None = None) -> set[str]:
    """Serials (upper case) that have a usable saved access code."""
    return set(saved_codes(paths))


def lookup(serial: str, paths: list[Path] | None = None) -> str | None:
    """The saved access code for ``serial``, or None."""
    return saved_codes(paths).get(str(serial).strip().upper())
