"""A log level switch that works on a running process and on one that starts per event.

Reference form, standard library only, one file an owner may copy into the product's package.

A level applies to the product's own package logger, never the root logger. `start()` puts the root at
WARNING, so libraries stay there, and puts the package logger at the start level. The level comes
from three places, strongest first:

1. The switch file, when it exists and has not expired. Default path `~/.log-switch/<name>`,
   or the path in `<PREFIX>_LOG_SWITCH`. Each line: `LEVEL [logger] [until=<ISO time>]`.
2. `<PREFIX>_LOG_LEVEL`, read at start.
3. INFO.

A line with no logger name, or with the name `package`, means the package logger. A library's logger
changes only when a line names it. A line that names `root` is refused: the root never moves. When
the switch lets go of the package logger it returns to the start level, and any other logger to the
level the program had given it.

The package logger is `Switch(..., package=...)`. With none given it is the package this file sits
in: `__package__`, else `__name__`, up to the first dot. A file run, or imported as a top-level
module named `log_switch`, sits in none, and then it is the lower-cased prefix with `-` as `_`.

A long-running service calls `check()` on each request: one `os.stat` at most once per interval,
and a re-read only when the file changed. A hook or CLI calls `start()` and gets the same file on
its next run. So one `echo DEBUG > file` flips both kinds with no restart, and `rm file` flips back.

A host with no writable home, such as a container, sets `<PREFIX>_LOG_SWITCH` to any path it can write.

Rules the switch keeps:
- It can never silence WARNING and above. A line asking for ERROR or CRITICAL is refused.
- Every change of a level or of its end, every refusal, expiry and ignored stale line is logged at
  WARNING, as the audit line, so a service whose level is WARNING still shows it.
- A line it cannot read changes nothing: an unknown level, a second word, a `=` in a logger name or
  a bad `until=`. A file with such lines and no good one leaves the level in force, until its end.
- No raised level lasts for ever. That is DEBUG, and any level below the default or below the one
  the logger works at without the switch: its own, else the one it takes from above, so `INFO` for
  a library that sits at the root's WARNING is raised too. With no `until=` it ends
  `default_minutes` (60) after the file was last written, so a process that starts after the end
  does not apply it again. `until=` overrides that end, earlier or later. An `until=` with no time
  zone is UTC. A switch file that can no longer be read or looked up does not hold a level past
  its end.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ALLOWED = ("DEBUG", "INFO", "WARNING")
FORMAT = "%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s"

log = logging.getLogger(__name__)


class Switch:
    def __init__(self, prefix: str, path: str | os.PathLike | None = None, interval: float = 1.0,
                 clock=time.time, environ=None, default_minutes: float = 60, *,
                 package: str | None = None):  # fmt: skip
        environ = os.environ if environ is None else environ
        self.prefix = prefix.upper()
        asked = environ.get(f"{self.prefix}_LOG_LEVEL", "INFO").upper()
        self.default = asked if asked in ALLOWED else "INFO"
        self.package = package or _own_package() or self.prefix.lower().replace("-", "_")
        if self.package == "root":  # getLogger("root") is the root logger
            raise ValueError("package names the product's own logger: the root logger never moves")
        name = self.prefix.lower().replace("_", "-")
        self.path = Path(path or environ.get(f"{self.prefix}_LOG_SWITCH")
                         or Path.home() / ".log-switch" / name)  # fmt: skip
        self.interval = interval
        self.clock = clock
        self.default_minutes = default_minutes
        self._next = 0.0
        self._seen: tuple | None = ()
        self._until: float | None = None
        self.levels: dict[str, str] = {}
        self._before: dict[str, int] = {}  # each named logger's own level before the switch first set it

    def start(self, stream=None) -> "Switch":
        """The one logging setup of the process. Lines go to stderr, never stdout."""
        logging.basicConfig(format=FORMAT, stream=stream or sys.stderr)
        # basicConfig does nothing when a handler is already there, so the levels are set here.
        logging.getLogger().setLevel(logging.WARNING)
        logging.getLogger(self.package).setLevel(self.default)
        self.check(force=True)
        return self

    def check(self, force: bool = False) -> None:
        """Cheap enough for every request. Never raises: a broken switch must not break the work."""
        now = self.clock()
        if not force and now < self._next:
            return
        self._next = now + self.interval
        try:
            self._apply(now)
        except Exception:  # the switch is diagnostics; the request goes on
            log.warning("log switch read failed path=%s", self.path, exc_info=True)

    def _apply(self, now: float) -> None:
        expired = self._until is not None and now >= self._until
        try:
            stat = self.path.stat()
            seen = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            log.debug("no log switch file path=%s", self.path)
            seen = None
        except OSError:
            self._seen = ()  # read it again once it can be looked up
            self._drop_if(expired)
            raise
        if seen == self._seen and not expired:
            return
        self._seen = seen
        try:
            wanted, until, refused = ({}, None, False) if seen is None else self._read(now, seen[0] / 1e9)
        except Exception:
            self._drop_if(expired)  # a file that can no longer be read must not hold a level past its end
            raise
        if refused and not wanted:  # nothing in the file can be read: the level in force stays
            self._drop_if(expired)
            return
        moved, self._until = until != self._until, until
        if wanted != self.levels or (moved and wanted):
            why = "expired" if expired and not wanted else "end moved" if wanted == self.levels else "file"
            self._set(wanted, why)

    def _drop_if(self, expired: bool) -> None:
        if expired:
            self._until = None
            self._set({}, "expired")

    def _read(self, now: float, written: float) -> tuple[dict[str, str], float | None, bool]:
        """(level by logger's real name, the first end among them, whether a line was refused)."""
        wanted: dict[str, str] = {}
        soonest, refused = None, False
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            parts = raw.split("#", 1)[0].split()
            if not parts:
                continue
            level, names, until = parts[0].upper(), [], None
            for part in parts[1:]:
                if part.startswith("until="):
                    until = _epoch(part[6:])
                    if until is None:
                        level = ""
                else:
                    names.append(part)
            if level not in ALLOWED or len(names) > 1 or any("=" in n or n == "root" for n in names):
                log.warning("log switch line refused line=%r allowed=%s", raw[:80], ",".join(ALLOWED))
                refused = True
                continue
            name = names[0] if names and names[0] != "package" else self.package
            if until is None and self._raises(level, name):
                until = written + self.default_minutes * 60
            if until is not None and now >= until:
                log.warning("log switch stale line ignored line=%r ended=%s path=%s", raw[:80], _iso(until), self.path)
                continue
            wanted[name] = level
            if until is not None:
                soonest = until if soonest is None else min(soonest, until)
        return wanted, soonest, refused

    def _raises(self, level: str, name: str) -> bool:
        """Whether this line shows more than the program does without the switch, so it must end."""
        number = logging.getLevelName(level)
        return level == "DEBUG" or number < logging.getLevelName(self.default) or number < self._without(name)

    def _without(self, name: str) -> int:
        """The level this logger works at with the switch off: its own, else the nearest one above it."""
        logger = logging.getLogger(name)
        while logger:
            if logger.name == self.package:
                return logging.getLevelName(self.default)
            own = self._before.get(logger.name, logger.level)
            if own:
                return own
            logger = logger.parent
        return logging.NOTSET

    def _set(self, wanted: dict[str, str], why: str) -> None:
        for name in set(self.levels) - set(wanted):
            before = self.default if name == self.package else self._before.pop(name, logging.NOTSET)
            logging.getLogger(name).setLevel(before)
        for name, level in wanted.items():
            logger = logging.getLogger(name)
            if name != self.package:
                self._before.setdefault(name, logger.level)
            logger.setLevel(level)
        was, self.levels = self.levels, dict(wanted)
        log.warning("log level changed why=%s was=%s now=%s default=%s until=%s path=%s",
                    why, _show(was), _show(wanted), self.default, _iso(self._until), self.path)  # fmt: skip


def _own_package() -> str:
    """The package this file sits in, or "" for a copy that sits in none."""
    top = (__package__ or __name__).split(".")[0]
    return "" if top in ("log_switch", "__main__") else top


def _iso(when: float | None) -> str:
    return "none" if when is None else datetime.fromtimestamp(when, timezone.utc).isoformat(timespec="seconds")


def _show(levels: dict[str, str]) -> str:
    return ",".join(f"{name}:{level}" for name, level in sorted(levels.items())) or "default"


def _epoch(text: str) -> float | None:
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        log.debug("until= is not an ISO time value=%r", text[:40])
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()
