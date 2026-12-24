"""Behaviour checks for a project's logging. Each raises AssertionError with what it saw.

A suite's own `test_logging_conformity.py` calls these with the project's real switch and one real
operation. Nothing here knows any project. Standard library only. The child checks need POSIX.

Every check reads what the operator would get: the line as the product's own handlers render it,
after their levels and filters, tracebacks included. A check's own formatter stands in only where
no product handler exists.

A "real handler" is one the product set up: not this module's capture, not the test runner's and
not a NullHandler. A line counts as written only by a handler that writes somewhere: a
StreamHandler or a subclass of it, or a class the fitter names in `writers`.

The content checks (`no_canary`, `one_record_per_input`, the two sink checks) turn every level on
first, and need a line from a logger under `logger_name`: a run that fails before the product logs
proves nothing. A sink check breaks the product's own streams. A handler with no stream needs
`break_sink(handler)`, a context manager that makes its target fail.

For servers and scrubbers: `library_loggers_stay_quiet`, `failed_call_text_stays_out`,
`sdk_text_stays_out`, `access_lines_go_through` and `scrubber_is_linear`.

A level applies to the product's package logger, never the root. The checks that write a bare switch
line take that logger's name and have no default for it. `bare_debug_stays_in_the_package` holds the
other half: at a bare `DEBUG` line the root and each library logger stay at WARNING or higher.

The level flip has three forms. `flips_without_restart` drives the switch inside the test process.
`flips_in_a_child` watches the real stderr of a running program in any language.
`next_start_reads_the_switch` is for a hook or CLI that lives under a second. A check that takes a
switch file writes it only under the system temp folder, or under the `switch_root` the caller
passes, so no test can flip a live service. A check that fails removes the switch file and re-reads,
so no level stays raised.
"""

from __future__ import annotations

import errno
import io
import itertools
import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout, suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus

FORGED = "1999-01-01 00:00:00,000 ERROR forged.line planted"
CANARIES = ("sk-CANARY-7f3a9e", "hunter2-CANARY", "canary.person@example.com", "CANARY message body")


# The switch's own lines name DEBUG too. They are not the product's DEBUG line.
_SWITCH_LINES = ("log level changed", "log switch")
# What a switch says when a raised level ends: on a running process, or at the next start.
_REVERT_LINES = ("log level changed", "stale line ignored")
# The level field of a DEBUG line: first on the line, or after a timestamp, or the level key of JSON.
_LEVEL_FIELD = re.compile(
    r"^(?:\d{4}-\d\d-\d\d[T ][\d:.,]+(?:Z|[+-]\d\d:?\d\d)?\s+)?\[?DEBUG\b"
    r'|"(?:level|levelname|severity)"\s*:\s*"(?:DEBUG|debug)"'
)
# The level field of a WARNING line, in the same places.
_WARNING_FIELD = re.compile(
    r"^(?:\d{4}-\d\d-\d\d[T ][\d:.,]+(?:Z|[+-]\d\d:?\d\d)?\s+)?\[?WARN(?:ING)?\b"
    r'|"(?:level|levelname|severity)"\s*:\s*"(?:WARNING|WARN|warning|warn)"'
)
# The code of logging's own error report, taken before any product can replace it.
_ERROR_REPORT = logging.Handler.handleError.__code__
_MARK = "conformity_probe"  # set on the records the checks write themselves
_PROBES = itertools.count()
_QUIET_PERIODS = 4  # how many quiet periods a read goes on for after its first line
# Libraries whose own detail holds headers, cookies, URLs with their query strings or whole messages.
LIBRARIES = ("httpx", "httpcore", "urllib3", "mcp", "asyncio")
# Libraries of HTTP and stdio servers that write whole replies or headers when left at DEBUG.
SERVER_LIBRARIES = ("sse_starlette", "httpcore", "httpx", "sse_starlette2", "httpcore2", "httpx2")
_PIECE = 8  # the shortest part of a planted value that is taken for the value itself
# What a scrubber that rewrites lines must get through: each is repeated to the size asked.
HOSTILE_SHAPES = {
    "one long plain run": "a",
    "a scheme-like token repeated": "x:/",
    "a URL start repeated": "http://a",
    "quotes and brackets repeated": "\"'[{(<",
    "many short words": "ab cd ",
}
# Seen to log whole replies, error text, headers or a path with a one-time token in it.
NEVER_UNLISTED = (*LIBRARIES, "sse_starlette.sse", "uvicorn.error")


class _Capture(logging.StreamHandler):
    """A handler of this module. It never counts as the product's."""


class _Collect(_Capture):
    """Hands each record it is sent to `keep`."""

    def __init__(self, keep):
        super().__init__(io.StringIO())
        self.keep = keep

    def emit(self, record):
        self.keep(record)


@contextmanager
def rendered(
    logger_name: str = "",
    fmt: str = "%(levelname)s %(name)s pid=%(process)d %(message)s",
    level: int = logging.NOTSET,
):
    """Capture what a handler on `logger_name` would write. By default it takes every level it is sent."""
    stream = io.StringIO()
    handler = _Capture(stream)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(fmt))
    logger = logging.getLogger(logger_name or None)
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)


def _message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:  # a bad format string: the raw parts are what logging's error report would show
        return f"{record.msg} {record.args}"


def _is_runners(handler: logging.Handler) -> bool:
    return type(handler).__module__.split(".")[0] == "_pytest"


def _is_real(handler: logging.Handler) -> bool:
    return not (isinstance(handler, (_Capture, logging.NullHandler)) or _is_runners(handler))


def _existing_loggers() -> dict[str, logging.Logger]:
    known = logging.root.manager.loggerDict
    return {name: known[name] for name in sorted(known) if isinstance(known[name], logging.Logger)}


def _in_tree(name: str, logger_name: str) -> bool:
    return not logger_name or name == logger_name or name.startswith(f"{logger_name}.")


def _under(logger_name: str) -> list[logging.Logger]:
    """Every existing logger below `logger_name`. With no name, every logger there is."""
    return [x for name, x in _existing_loggers().items() if name != logger_name and _in_tree(name, logger_name)]


def _chain(logger_name: str) -> list[logging.Logger]:
    """The logger and its ancestors, as far as `propagate` lets a line go."""
    logger, found = logging.getLogger(logger_name or None), []
    while logger:
        found.append(logger)
        logger = logger.parent if logger.propagate else None
    return found


def _real_handlers(logger_name: str) -> list[logging.Handler]:
    """The product's handlers that a line from this logger can reach."""
    return [h for logger in _chain(logger_name) for h in logger.handlers if _is_real(h)]


def _product_loggers(logger_name: str) -> list[logging.Logger]:
    return list(dict.fromkeys([logging.getLogger(), *_chain(logger_name), *_under(logger_name)]))


def _product_handlers(logger_name: str) -> list[logging.Handler]:
    """Every handler the product writes with: the root's, the logger's chain and each logger below it."""
    return list(dict.fromkeys(h for x in _product_loggers(logger_name) for h in x.handlers if _is_real(h)))


def _cut_off_points(logger_name: str) -> list[logging.Logger]:
    """Where a capture must sit to see each product line once: the root and each logger that stops them."""
    return [x for x in _product_loggers(logger_name) if x is logging.root or not x.propagate]


@contextmanager
def _attached(handler: logging.Handler, loggers: list[logging.Logger]):
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


@contextmanager
def _tapped(handlers: list[logging.Handler], seen):
    """Call `seen(handler, record)` for each record a handler writes, after its level and filters."""
    saved = []
    for handler in handlers:

        def emit(record, handler=handler, send=handler.emit):
            seen(handler, record)
            send(record)

        saved.append((handler, handler.__dict__.get("emit")))
        handler.emit = emit
    try:
        yield
    finally:
        for handler, had in reversed(saved):
            if had is None:
                del handler.emit
            else:
                handler.emit = had


@contextmanager
def _every_level(logger_name: str):
    """The root, the product logger, each logger below with a level of its own and each handler, all open."""
    set_below = [x for x in _under(logger_name) if x.level]
    loggers = list(dict.fromkeys([logging.getLogger(), logging.getLogger(logger_name or None), *set_below]))
    levels = [(x, x.level) for x in loggers]
    levels += [(h, h.level) for h in _product_handlers(logger_name)]
    for item, _ in levels:
        item.setLevel(logging.DEBUG if isinstance(item, logging.Logger) else logging.NOTSET)
    try:
        yield
    finally:
        for item, was in reversed(levels):
            item.setLevel(was)


@contextmanager
def _audit():
    """The messages at WARNING and above, wherever the logger that wrote them sends them."""
    lines: list[str] = []
    handler = _Collect(lambda record: lines.append(_message(record)))
    handler.setLevel(logging.WARNING)
    cut_off = [x for x in _existing_loggers().values() if not x.propagate]
    with _attached(handler, [logging.getLogger(), *cut_off]):
        yield lines


@contextmanager
def _every_line(logger_name: str):
    """(record, line) for what the product would write with every level on."""
    written: list[tuple[logging.LogRecord, str]] = []
    handlers = _product_handlers(logger_name)
    plain = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")

    def line(formatter, record) -> str:
        try:
            return formatter.format(record)
        except Exception:  # logging would report the raw parts, so read those
            return _message(record)

    def by_the_product(handler, record):
        written.append((record, line(handler, record)))

    def by_no_handler(record):
        if not any(h in handlers for h in _real_handlers(record.name)):
            written.append((record, line(plain, record)))

    stand_in = _attached(_Collect(by_no_handler), _cut_off_points(logger_name))
    with _every_level(logger_name), stand_in, _tapped(handlers, by_the_product):
        yield written


def _own_lines(written, logger_name: str) -> list[str]:
    """The product's lines among `written`: not another library's, not the switch's, not a check's."""
    return [
        line
        for record, line in written
        if _in_tree(record.name, logger_name)
        and not hasattr(record, _MARK)
        and not any(own in _message(record) for own in _SWITCH_LINES)
    ]


@contextmanager
def fresh_root():
    """The root logger with no handler, as in a new process. Set the project's logging up inside it.

    A test runner's handlers make `basicConfig` do nothing, so the product's own handler would never
    be built and could not be checked. On the way out the root logger is as it was, the runner's
    handlers included, and so is the level of every logger that already existed.
    """
    root = logging.getLogger()
    before, level, disabled = list(root.handlers), root.level, root.manager.disable
    levels = [(x, x.level) for x in _existing_loggers().values()]
    for handler in before:
        root.removeHandler(handler)
    try:
        yield root
    finally:
        for handler in [h for h in root.handlers if not _is_runners(h)]:
            root.removeHandler(handler)
        runner_is_back = any(_is_runners(h) for h in root.handlers)  # it has attached its own since
        for handler in before:
            if not (runner_is_back and _is_runners(handler)):
                root.addHandler(handler)
        root.setLevel(level)
        for logger, was in levels:
            logger.setLevel(was)
        logging.disable(disabled)


def _real_home() -> Path:
    """The account's home, whatever a test has set HOME to."""
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return Path.home()


def _temp_roots() -> list[str]:
    """The system temp folders, links resolved. One that holds the account's home is no temp folder."""
    named = [tempfile.gettempdir(), *(["/tmp"] if os.name == "posix" else [])]
    home = os.path.realpath(_real_home()) + os.sep
    return [root for root in map(os.path.realpath, named) if not home.startswith(os.path.join(root, ""))]


def _switch_path(switch_file, switch_root=None) -> Path:
    """The switch file a check may write: under a system temp folder or under `switch_root`.

    Anywhere else it could be the file a running service reads. Both the folder that holds the name
    and what the name resolves to must be inside, so a link neither leads out nor stands outside.
    """
    return temp_path(switch_file, switch_root)


def temp_path(
    named, root=None, what: str = "a switch file", why: str = "a test must never flip a live service",
    hint: str = "Point the program at tmp_path, or pass switch_root=",
) -> Path:  # fmt: skip
    """A path a check may write, held to the rule `_switch_path` states for a switch file."""
    path = os.fspath(named)
    roots = _temp_roots() + ([os.path.realpath(root)] if root is not None else [])
    held_in = os.path.join(os.path.realpath(os.path.dirname(path) or "."), "")
    target = os.path.realpath(path)
    inside = any(held_in.startswith(os.path.join(r, "")) for r in roots) and any(
        target.startswith(os.path.join(r, "")) for r in roots
    )
    assert inside, f"refusing {what} outside {roots}: {why}: {path} (resolves to {target}). {hint}"
    return Path(path)


def _require_package(logger_name: str) -> None:
    """A bare switch line moves the package logger, so no check that writes one may take the root for it."""
    assert logger_name not in ("", "root"), "name the product's package logger: a bare line never moves the root"


def _put_back(check, switch_file: Path) -> None:
    """A check that failed leaves no switch file and no raised level behind."""
    switch_file.unlink(missing_ok=True)
    with suppress(Exception):  # the failure already on its way out is the one to report
        check()


def _reaches_a_real_handler(logger_name: str, level: int, writers: tuple = ()) -> bool:
    """Whether one line from the logger is written by a real handler, past levels and filters."""
    token = f"reach-{next(_PROBES)}"
    handlers = [h for h in _real_handlers(logger_name) if isinstance(h, (logging.StreamHandler, *writers))]
    hits: list[bool] = []

    def seen(_handler, record):
        if getattr(record, _MARK, None) == token:  # by identity: a filter may rewrite the message
            hits.append(True)

    with _tapped(handlers, seen):
        logging.getLogger(logger_name or None).log(level, "conformity reach probe", extra={_MARK: token})
    return bool(hits)


def _own_debug(poke, logger_name: str, writers: tuple) -> list[str]:
    """The DEBUG lines of the product that its handlers write during one real operation."""
    got: list[str] = []

    def seen(_handler, record):
        said = _message(record)
        if record.levelno <= logging.DEBUG and _in_tree(record.name, logger_name):
            if not any(own in said for own in _SWITCH_LINES):
                got.append(said)

    handlers = [h for h in _product_handlers(logger_name) if isinstance(h, (logging.StreamHandler, *writers))]
    with _tapped(handlers, seen):
        poke()
    return got


def operation_writes_debug(poke, logger_name: str, writers: tuple = ()) -> None:
    """With every level forced open, one real operation writes a DEBUG line of the product's own.

    No switch is touched, so a red here says the product has no DEBUG line on this path, or holds a
    flag of its own, and says nothing about the switch. Set the logging up first, as for the flip.
    """
    _require_package(logger_name)
    with _every_level(logger_name):
        got = _own_debug(poke, logger_name, writers)
    assert got, (
        f"with every level forced open the operation wrote no DEBUG line under {logger_name} to a real handler: "
        "it has none on this path, it logs under another logger, or it holds a flag read once and kept"
    )


def _why_no_debug(poke, logger_name: str, writers: tuple) -> str:
    """Tells a product with no DEBUG line from a switch that does not reach the one it has."""
    said = (
        "the switch works (a DEBUG probe on the package logger came) and the operation wrote no DEBUG line "
        "of the product's own"
    )
    try:
        operation_writes_debug(poke, logger_name, writers)
    except AssertionError as none_at_all:
        return f"{said}, and not because of the switch: {none_at_all}"
    return (
        f"{said}, yet it does with every level forced open: a logger or handler on that line's way holds a "
        "level of its own that the switch does not move. Or is the level read once and kept?"
    )


def flips_without_restart(
    check, switch_file: Path, logger_name: str, poke=None, writers: tuple = (), *, switch_root=None
) -> None:
    """DEBUG is off, comes on, and goes off again in this one process. Each change leaves an audit line.

    `logger_name` is the product's package logger, the one a bare `DEBUG` line moves.
    `check` is the project's own re-read call, the one its request path runs. A DEBUG line is on only
    when a real handler writes it: a logger set to DEBUG behind an INFO handler writes nothing.
    `poke`, when given, is one real operation of the product. It runs before the flip and after it,
    and the product's own DEBUG line must follow the flip: a level read once and kept shows here.
    A red from `poke` says whether the line exists at all; `operation_writes_debug` proves that alone.
    """
    switch_file = _switch_path(switch_file, switch_root)
    _require_package(logger_name)
    pid = os.getpid()

    def written(level: int) -> bool:
        return _reaches_a_real_handler(logger_name, level, writers)

    def handlers():
        return _real_handlers(logger_name) or "none at all (set the logging up inside fresh_root())"

    switch_file.unlink(missing_ok=True)
    try:
        check()
        default_is_sound = written(logging.ERROR) and not written(logging.DEBUG)
        assert default_is_sound, f"at the default level DEBUG must be off and ERROR on, handlers: {handlers()}"
        if poke:
            assert not _own_debug(poke, logger_name, writers), "at the default level the operation wrote a DEBUG line"
        with _audit() as audit:  # the audit line must show at a WARNING level
            switch_file.write_text("DEBUG\n")
            check()
            if not written(logging.DEBUG):
                enabled = logging.getLogger(logger_name).isEnabledFor(logging.DEBUG)
                behind = f": no handler on the chain of {logger_name} takes DEBUG: {handlers()}" if enabled else ""
                raise AssertionError(f"the switch file said DEBUG and no DEBUG line came{behind}")
            if poke and not _own_debug(poke, logger_name, writers):
                raise AssertionError(_why_no_debug(poke, logger_name, writers))
            switch_file.unlink()
            check()
            back = written(logging.ERROR) and not written(logging.DEBUG)
            assert back, "the switch file is gone and DEBUG is still on"
            if poke:
                assert not _own_debug(poke, logger_name, writers), (
                    "the switch file is gone and the operation still writes DEBUG"
                )
        assert os.getpid() == pid
        lines = [line for line in audit if "log level changed" in line]
        assert len(lines) >= 2, f"each level change must log one audit line, saw {lines}"
    finally:
        _put_back(check, switch_file)


def _assert_errors_get_out(name: str, state: str, writers: tuple) -> None:
    shown, logger = name or "root", logging.getLogger(name or None)
    assert not logger.disabled, f"{state}: the logger {shown} is disabled"
    for level in (logging.WARNING, logging.ERROR):
        assert logger.isEnabledFor(level) and _reaches_a_real_handler(name, level, writers), (
            f"{state} silenced a {logging.getLevelName(level)} line: from the logger {shown} "
            "it reached no real handler on its chain"
        )


def never_silences_errors(
    check, switch_file: Path, logger_name: str, writers: tuple = (), *, switch_root=None
) -> None:
    """In every switch state a WARNING and an ERROR reach a real handler from each logger of the product.

    That is `logger_name` and every existing logger below it. A request to turn them off, for all or
    for the product's logger, is refused and logged. `logging.disable` stays below WARNING.
    """
    switch_file = _switch_path(switch_file, switch_root)
    _require_package(logger_name)
    off = ("ERROR", "CRITICAL", "OFF", "100")
    asked = [None, "DEBUG", "INFO", "WARNING", *off]
    asked += [f"{value} {logger_name}" for value in off]
    try:
        for value in asked:
            state = f"switch value {value}" if value else "no switch file"
            with _audit() as audit:
                if value is None:
                    switch_file.unlink(missing_ok=True)
                else:
                    switch_file.write_text(f"{value}\n")
                check()
                disabled = logging.root.manager.disable
                assert disabled < logging.WARNING, f"{state}: logging.disable({disabled}) is in force in the product"
                for name in [logger_name, *(x.name for x in _under(logger_name))]:
                    _assert_errors_get_out(name, state, writers)
            if value and value.split()[0] in off:
                assert any("refused" in line for line in audit), f"{state} was not refused in the log"
        switch_file.unlink()
        check()
    finally:
        _put_back(check, switch_file)


def reverts_by_itself(
    check,
    switch_file: Path,
    advance,
    logger_name: str,
    default_minutes: float = 60,
    clock=time.time,
    writers: tuple = (),
    *,
    switch_root=None,
) -> None:
    """A raised level ends without anyone touching the file, with `until=` and without it.

    `clock` is the switch's clock and `advance(seconds)` moves it. A DEBUG line with no `until=` must
    be off `default_minutes` after the file was written. The end is logged, either by the running
    process or, for a program that sets up on each start, as a stale line ignored.
    """
    switch_file = _switch_path(switch_file, switch_root)
    _require_package(logger_name)

    def debug_is_written() -> bool:
        return _reaches_a_real_handler(logger_name, logging.DEBUG, writers)

    cases = (
        (True, 120, "the until= time passed and DEBUG is still on"),
        (False, default_minutes * 60 + 60, "a DEBUG line with no until= is still on after its default end"),
    )
    try:
        for with_until, seconds, still_on in cases:
            now = clock()
            until = f" until={datetime.fromtimestamp(now + 60, timezone.utc).isoformat()}" if with_until else ""
            line = f"DEBUG{until}\n"
            switch_file.write_text(line)
            os.utime(switch_file, (now, now))  # written at the switch's own time, however far it has moved
            check()
            assert debug_is_written(), f"the switch line {line.strip()!r} did not take effect"
            advance(seconds)
            with _audit() as audit:
                check()
                assert not debug_is_written(), still_on
            assert any(said in entry for said in _REVERT_LINES for entry in audit), "the revert left no audit line"
        switch_file.unlink()
        check()
    finally:
        _put_back(check, switch_file)


def _assert_only_the_package_moved(state: str, libraries: tuple) -> None:
    root = logging.getLogger().level
    assert root >= logging.WARNING, f"{state}: the root logger is at {logging.getLevelName(root)}, not WARNING"
    for name in libraries:
        level = logging.getLogger(name).getEffectiveLevel()
        assert level >= logging.WARNING, f"{state}: the library logger {name} is at {logging.getLevelName(level)}"
        reached = _reaches_a_real_handler(name, logging.DEBUG, (logging.Handler,))  # any real handler at all
        assert not reached, f"{state}: a DEBUG line from the library logger {name} reached a real handler"


def bare_debug_stays_in_the_package(
    check,
    switch_file: Path,
    logger_name: str,
    libraries: tuple = LIBRARIES,
    writers: tuple = (),
    *,
    switch_root=None,
) -> None:
    """A bare `DEBUG` line raises the package logger `logger_name` and neither the root nor a library.

    Before the line, at it and after the file is removed, the root logger and each of `libraries` are
    at WARNING or higher and a library's DEBUG record reaches no real handler. A DEBUG line of the
    package must reach one while the line stands, or nothing was flipped and the check proved nothing.
    """
    switch_file = _switch_path(switch_file, switch_root)
    _require_package(logger_name)
    switch_file.unlink(missing_ok=True)
    try:
        check()
        _assert_only_the_package_moved("with no switch file", libraries)
        switch_file.write_text("DEBUG\n")
        check()
        _assert_only_the_package_moved("at a bare DEBUG line", libraries)
        assert _reaches_a_real_handler(logger_name, logging.DEBUG, writers), (
            f"the switch file said DEBUG and no DEBUG line of {logger_name} reached a real handler, "
            "so this check proved nothing"
        )
        switch_file.unlink()
        check()
        _assert_only_the_package_moved("with the switch file removed", libraries)
    finally:
        _put_back(check, switch_file)


def refuses_an_unlisted_logger(
    check, switch_file: Path, logger_name: str, listed: tuple = (), libraries: tuple = NEVER_UNLISTED
) -> None:
    """A switch line that names a library the product did not list changes nothing and is refused aloud.

    `listed` holds the libraries the product lets a line move. Each of `libraries` not in it is tried,
    since some of them log whole replies, and so is the root.
    """
    switch_file = _switch_path(switch_file)
    _require_package(logger_name)
    tried = [x for x in (*libraries, "root") if not any(x == y or x.startswith(y + ".") for y in listed)]
    assert len(tried) > 1, "every library this check knows is listed, so it proved nothing: pass libraries="
    switch_file.unlink(missing_ok=True)
    try:
        check()
        for name in tried:
            logger = logging.getLogger("" if name == "root" else name)
            before = logger.level, logger.getEffectiveLevel()
            with _audit() as audit:
                switch_file.write_text(f"DEBUG {name}\n")
                check()
            assert (logger.level, logger.getEffectiveLevel()) == before, f"a switch line moved the unlisted {name}"
            assert audit, f"the line for the unlisted {name} was dropped with no line at WARNING"
    finally:
        _put_back(check, switch_file)


def _is_debug_line(line: str, marker: str | None, switch_file: Path) -> bool:
    found = _LEVEL_FIELD.search(line) if marker is None else marker in line
    return bool(found) and not any(own in line for own in (*_SWITCH_LINES, str(switch_file)))


def _pump(stream, lines: queue.Queue) -> None:
    for line in iter(stream.readline, ""):
        lines.put(line.rstrip("\n"))
    lines.put(None)  # the child closed its stderr


def _read(lines: queue.Queue, first: float, quiet: float, limit: float, done=None) -> list[str]:
    """Wait `first` seconds for a line, then read until `done`, a quiet period or a few of them have passed.

    A child that writes more often than every `quiet` seconds, such as a heartbeat, is never quiet,
    so a read ends `_QUIET_PERIODS` quiet periods after its first line. `limit` caps the wait.
    """
    got, wait, end = [], first, time.monotonic() + limit
    while (left := end - time.monotonic()) > 0:
        try:
            line = lines.get(timeout=min(wait, left))
        except queue.Empty:
            break
        if line is None:
            lines.put(None)
            break
        got.append(line)
        if done and done(got):
            break
        if len(got) == 1:
            end = min(end, time.monotonic() + _QUIET_PERIODS * quiet)
        wait = quiet
    return got


def _leads_its_group(child: subprocess.Popen) -> bool:
    try:
        return os.getpgid(child.pid) == child.pid
    except ProcessLookupError:  # already gone: nothing is left to tell
        return True


def _signal_group(group: int, number: int) -> None:
    """A group with this id exists only if the child of this pid made it, so no other process is hit."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(group, number)


def _end(child: subprocess.Popen) -> None:
    """End the child and every process left in its group, such as the server behind a wrapper."""
    _signal_group(child.pid, signal.SIGTERM)
    child.terminate()
    try:
        child.wait(5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(5)
    _signal_group(child.pid, signal.SIGKILL)


def flips_in_a_child(
    start,
    poke,
    switch_file: Path,
    debug_marker: str | None = None,
    timeout: float = 20.0,
    quiet: float = 0.5,
    *,
    switch_root=None,
) -> None:
    """The flip seen from outside a running program, in any language, on its real stderr.

    `start()` returns a `subprocess.Popen` whose stderr is a text-mode pipe, its switch set to
    `switch_file`, started with `start_new_session=True` so that all it starts can be ended with it.
    `poke()` sends that child one real request. A switch re-reads on an interval, so the check pokes
    again until the change shows or `timeout` passes. Each request must make the child write a line
    at INFO or above, or the revert cannot be seen. Raise `quiet` for a child that both writes a
    heartbeat and takes longer than a few quiet periods to answer. A DEBUG line is one whose level
    field says DEBUG; for another layout give `debug_marker`, a text that only a DEBUG line holds.
    The child and its group are always ended.
    """
    switch_file = _switch_path(switch_file, switch_root)
    switch_file.unlink(missing_ok=True)
    child = start()
    lines: queue.Queue = queue.Queue()
    reader = None

    def request(first: float, done=None) -> list[str]:
        poke()
        return _read(lines, first, quiet, timeout, done)

    def debug(got: list[str]) -> bool:
        return any(_is_debug_line(line, debug_marker, switch_file) for line in got)

    def poke_until(done, failure: str, early=None) -> None:
        end = time.monotonic() + timeout
        while True:
            got = request(min(1.0, max(end - time.monotonic(), 0.1)), early)
            if done(got):
                return
            assert child.poll() is None, f"the child exited {child.returncode} while the check was running"
            assert time.monotonic() < end, f"{failure} within {timeout}s, last lines: {got[-3:]}"

    try:
        assert _leads_its_group(child), (
            "start() must pass start_new_session=True, or a server behind a wrapper outlives the check"
        )
        assert child.stderr is not None and isinstance(child.stderr, io.TextIOBase), (
            "start() must give the child a text-mode stderr pipe"
        )
        reader = threading.Thread(target=_pump, args=(child.stderr, lines), daemon=True)
        reader.start()
        before = request(timeout)
        assert before, "the child wrote nothing to stderr, so this check proved nothing"
        assert not debug(before), "DEBUG is on before any switch file exists"
        switch_file.write_text("DEBUG\n")
        poke_until(debug, "the switch file said DEBUG and no DEBUG line came", early=debug)
        switch_file.unlink()
        _read(lines, quiet, quiet, timeout)  # what was still on its way belongs to the raised level
        poke_until(lambda got: got and not debug(got), "the switch file is gone and no request ran without DEBUG")
        after = request(timeout)
        assert after, "the child wrote nothing for a request after the revert, so the revert is unproven"
        assert not debug(after), "the switch file is gone and DEBUG is still on"
    finally:
        _end(child)
        if reader:
            reader.join(5)
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe and not (pipe is child.stderr and reader and reader.is_alive()):
                with suppress(OSError):  # closing a dead child's pipe can report it broken
                    pipe.close()
        switch_file.unlink(missing_ok=True)
    assert not (reader and reader.is_alive()), (
        "the child was ended and something still holds its stderr: a process it started outside its group"
    )


def _read_log(log_file) -> tuple[bytes, int | None]:
    if log_file is None:
        return b"", None
    try:
        return Path(log_file).read_bytes(), os.stat(log_file).st_mtime_ns
    except FileNotFoundError:
        return b"", None


def _one_start(argv, env, stdin, timeout, returncode, log_file) -> list[str]:
    """The lines one start writes: to stderr, or what it adds to `log_file` when one is given.

    A file that was truncated or replaced, so that it no longer begins as it did, is read whole.
    """
    before, stamp = _read_log(log_file)
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **env})  # fmt: skip
    assert done.returncode == returncode, f"the program exited {done.returncode}: {done.stderr[-300:]}"
    if log_file is None:
        return done.stderr.splitlines()
    after, stamp_after = _read_log(log_file)
    rewritten = after == before and stamp_after != stamp
    added = after[len(before) :] if after.startswith(before) and not rewritten else after
    return added.decode("utf-8", "replace").splitlines()


def _age(switch_file: Path, default_minutes: float) -> None:
    """Make the switch file one written just over `default_minutes` ago."""
    old = time.time() - default_minutes * 60 - 60
    os.utime(switch_file, (old, old))


def next_start_reads_the_switch(
    argv: list[str],
    env: dict[str, str],
    switch_file: Path,
    debug_marker: str | None = None,
    stdin: str = "",
    timeout: float = 30.0,
    returncode: int = 0,
    default_minutes: float = 60,
    *,
    log_file=None,
    switch_root=None,
) -> None:
    """For a program that lives under a second, such as a hook or a CLI: each start reads the switch.

    Runs the real program four times: no switch file and no DEBUG line, DEBUG written and a DEBUG
    line, file removed and none, DEBUG written longer than `default_minutes` ago and none. `env` must
    point the program at `switch_file`. The lines are read from stderr. For a program that logs to a
    file, pass its path as `log_file`: the lines each start adds there are read instead.
    """
    switch_file = _switch_path(switch_file, switch_root)
    where = "stderr" if log_file is None else str(log_file)

    def debug_lines() -> list[str]:
        lines = _one_start(argv, env, stdin, timeout, returncode, log_file)
        return [x for x in lines if _is_debug_line(x, debug_marker, switch_file)]

    switch_file.unlink(missing_ok=True)
    try:
        assert not debug_lines(), "DEBUG is on before any switch file exists"
        switch_file.write_text("DEBUG\n")
        assert debug_lines(), f"the switch file said DEBUG and the next start wrote no DEBUG line to {where}"
        switch_file.unlink()
        assert not debug_lines(), "the switch file is gone and the next start still wrote a DEBUG line"
        switch_file.write_text("DEBUG\n")
        _age(switch_file, default_minutes)
        assert not debug_lines(), (
            f"a switch file written over {default_minutes:g} minutes ago still gives DEBUG, "
            "so it is on past its default end"
        )
    finally:
        switch_file.unlink(missing_ok=True)


def each_start_writes_one_audit_line(
    argv: list[str],
    env: dict[str, str],
    switch_file: Path,
    stdin: str = "",
    timeout: float = 30.0,
    returncode: int = 0,
    default_minutes: float = 60,
    *,
    warning_marker: str | None = None,
    log_file=None,
    switch_root=None,
) -> None:
    """For a program that starts per event: each level change, refusal and end writes one WARNING line.

    Five starts: no switch file (no audit line), a DEBUG line (one: the change), a level that would
    silence warnings (one: refused), a DEBUG line past its end (one: the end), the file removed
    (none). An audit line is one below DEBUG that holds the switch's own words, as the other checks
    read them. It must read WARNING in its level field; for another layout give `warning_marker`, a
    text that only a WARNING line holds. `env`, `log_file` and the rest are as in
    `next_start_reads_the_switch`.
    """
    switch_file = _switch_path(switch_file, switch_root)

    def one_start(state: str, said: tuple) -> None:
        lines = _one_start(argv, env, stdin, timeout, returncode, log_file)
        audit = [x for x in lines if any(own in x for own in _SWITCH_LINES) and not _LEVEL_FIELD.search(x)]
        if not said:
            assert not audit, f"{state} changes nothing and the start wrote an audit line: {audit}"
            return
        assert len(audit) == 1, f"{state} is one event and the start wrote {len(audit)} audit lines: {audit}"
        assert any(word in audit[0] for word in said), f"{state}: the audit line says none of {said}: {audit[0]}"
        warns = _WARNING_FIELD.search(audit[0]) if warning_marker is None else warning_marker in audit[0]
        assert warns, f"{state}: the audit line is not at WARNING, so a service at that level hides it: {audit[0]}"

    switch_file.unlink(missing_ok=True)
    try:
        one_start("no switch file", ())
        switch_file.write_text("DEBUG\n")
        one_start("a DEBUG line", ("log level changed",))
        switch_file.write_text("ERROR\n")
        one_start("an ERROR line", ("refused",))
        switch_file.write_text("DEBUG\n")
        _age(switch_file, default_minutes)
        one_start("a DEBUG line past its end", _REVERT_LINES)
        switch_file.unlink()
        one_start("the switch file removed", ())
    finally:
        switch_file.unlink(missing_ok=True)


def _drive(run, logger_name: str) -> None:
    """Run one operation. Its failure is logged as a caller would log it, so the traceback is read."""
    try:
        run()
    except NotImplementedError:  # an unfitted stub is no operation at all
        raise
    except Exception:
        logging.getLogger(logger_name or None).warning("operation failed", exc_info=True, extra={_MARK: "check"})


def _pieces(canary: str) -> list[str]:
    """Each run of `_PIECE` characters that tells this value apart.

    A run of lower-case words, or of a documentation domain, is left out: an honest line may hold it.
    A value made of nothing else keeps every run.
    """
    every = [canary[i : i + _PIECE] for i in range(len(canary) - _PIECE + 1)]
    telling = [p for p in every if not (re.fullmatch(r"[a-z ]+", p) or p in "@example.com")]
    return telling or every


def _leak_form(text: str, canary: str) -> str:
    """How the value shows in the text: exactly, URL-quoted or as a piece of it. "" when it does not."""
    if canary in text:
        return "exact"
    if any(form in text for form in (quote(canary), quote(canary, safe=""), quote_plus(canary))):
        return "URL-quoted"
    part = next((p for p in _pieces(canary) if p in text), None)
    return "" if part is None else f"a piece: {part!r}"


def _leaks(text: str, canaries) -> list[str]:
    return [f"{c!r} ({form})" for c in canaries if (form := _leak_form(text, c))]


def no_canary(run, logger_name: str = "", canaries=CANARIES) -> None:
    """With every level on, no planted secret, address or message text reaches a rendered line.

    A value counts as out when a line holds it exactly, URL-quoted, or as any telling run of 8 of
    its characters, so a value cut short is caught. The failure says which form was seen.

    `run(canaries)` drives one real operation with the canaries as its inputs. It may raise: an
    error path is where a secret most often leaks, so the traceback is read too.
    """
    with _every_line(logger_name) as written:
        _drive(lambda: run(canaries), logger_name)
    text = "\n".join(line for _, line in written)
    leaked = _leaks(text, canaries)
    assert not leaked, f"planted values reached the log: {', '.join(leaked)}"
    assert _own_lines(written, logger_name), (
        "the operation wrote no log line of the product's own at DEBUG, so this check proved nothing"
    )


def one_record_per_input(run, logger_name: str = "") -> None:
    """An input holding a line break cannot start a forged log line. `run(text)` drives one operation."""
    with _every_line(logger_name) as written:
        _drive(lambda: run(f"harmless\n{FORGED}\r\n{FORGED}"), logger_name)
    forged = [x for _, line in written for x in line.splitlines() if x.startswith(FORGED[:23])]
    assert not forged, f"an input forged {len(forged)} log line(s)"
    assert _own_lines(written, logger_name), (
        "the operation wrote no log line of the product's own at DEBUG, so this check proved nothing"
    )


def no_argument_reaches_a_line(run, names, logger_name: str = "", *, others=None, refused=()) -> None:
    """At DEBUG, plant a marked value in each argument of an operation in turn. None may reach a line.

    `run(**arguments)` drives one real operation, `names` are its argument names, and `others` gives a
    working value for those that need one while another is planted; the rest get "plain". Tracebacks
    are read too. The failure names every argument whose value got out, and every one for which
    nothing is proven: its run wrote no line of the product's own, or raised before its value showed.

    A first run with working values only must return, or every planted run could die before the line
    that leaks. `refused` names the arguments whose marked value the operation refuses by design, such
    as one of a fixed set: their run must raise, and its lines are still searched.
    """
    names, others = list(names), dict(others or {})
    assert names, "name at least one argument, or nothing is planted"
    refused = set(refused)
    assert refused <= set(names), f"refused names no argument of the operation: {sorted(refused - set(names))}"
    working = {n: others.get(n, "plain") for n in names}
    try:
        with _every_line(logger_name):
            run(**working)
    except NotImplementedError:
        raise
    except Exception as error:
        raise AssertionError(
            f"the run with working values only raised {type(error).__name__}, so no planted run proves anything: "
            "give a working value in others to each argument that needs one"
        ) from error
    leaked, unproven, stopped, accepted = {}, [], [], []
    for number, name in enumerate(names):
        mark = f"zq{number}x7f3a9e"
        arguments = {**working, name: mark}
        raised = []

        def planted(arguments=arguments, raised=raised):
            try:
                run(**arguments)
            except Exception:
                raised.append(True)
                raise

        with _every_line(logger_name) as written:
            _drive(planted, logger_name)
        hit = [(record.name, line, at) for record, line in written if (at := line.casefold().find(mark)) >= 0]
        if hit:
            logger, line, at = hit[0]
            leaked[name] = f"{len(hit)} line(s), first from the logger {logger}: {line[max(at - 150, 0) : at + 40]!r}"
        elif not _own_lines(written, logger_name):
            unproven.append(name)
        elif raised and name not in refused:
            stopped.append(name)
        if name in refused and not raised:
            accepted.append(name)
    found = [f"the value of argument {name!r} reached {where}" for name, where in leaked.items()]
    if unproven:
        found.append(f"no log line of the product's own, so nothing is proven for the arguments {unproven}")
    if stopped:
        found.append(
            f"the run raised before the value showed, so nothing is proven for the arguments {stopped}: "
            "give a value the operation accepts, or name in refused one it refuses by design"
        )
    if accepted:
        found.append(f"refused names arguments whose marked value the operation took: {accepted}")
    assert not found, "; ".join(found)


class _FullDisk(io.StringIO):
    """A stream no line can be written to. `writes` counts the lines that tried."""

    writes = 0

    def write(self, _text):
        self.writes += 1
        raise OSError(errno.ENOSPC, "No space left on device")


class _ByWriter(io.TextIOBase):
    """A stderr that keeps apart what logging's error report writes and what the product writes."""

    def __init__(self):
        super().__init__()
        self.report: list[str] = []
        self.product: list[str] = []

    def writable(self):
        return True

    def write(self, text):
        frame = sys._getframe(1)
        while frame and frame.f_code is not _ERROR_REPORT:
            frame = frame.f_back
        (self.report if frame else self.product).append(text)
        return len(text)


@contextmanager
def _broken_sinks(logger_name: str, break_sink):
    """Make every product handler's write fail.

    Yields (lines that tried, handlers that could not be broken, whether a failed stream write was
    left to a `handleError` of the product's own). With no product handler at all, one of this
    function's own stands in for it.
    """
    sink, custom, unbroken = _FullDisk(), [], []
    handlers = _product_handlers(logger_name)
    with ExitStack() as stack:
        if not handlers:
            stack.enter_context(_attached(logging.StreamHandler(sink), _cut_off_points(logger_name)))
        for handler in handlers:
            if isinstance(handler, logging.StreamHandler):
                stack.callback(setattr, handler, "stream", handler.stream)
                handler.stream = sink
            elif break_sink:
                stack.enter_context(break_sink(handler))
                stack.enter_context(_tapped([handler], lambda *_: custom.append(True)))
            else:
                unbroken.append(handler)
        own = any("handleError" in vars(h) or type(h).handleError is not logging.Handler.handleError for h in handlers)
        yield lambda: sink.writes + len(custom), unbroken, lambda: own and sink.writes > 0


def _cannot_break(unbroken) -> str:
    return f"cannot make {unbroken} fail: pass break_sink, a context manager that fails that handler's target"


def _flush_standard_streams() -> None:
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        with suppress(Exception):  # a closed or replaced stream has nothing to flush
            stream.flush()


@contextmanager
def _descriptors():
    """Yields a dict that holds, on the way out, what reached file descriptors 1 and 2 meanwhile."""
    got = {1: "", 2: ""}
    _flush_standard_streams()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        saved = {1: os.dup(1), 2: os.dup(2)}
        try:
            os.dup2(out.fileno(), 1)
            os.dup2(err.fileno(), 2)
            yield got
        finally:
            _flush_standard_streams()
            for number, was in saved.items():
                os.dup2(was, number)
                os.close(was)
            for number, file in ((1, out), (2, err)):
                file.seek(0)
                got[number] = file.read().decode("utf-8", "replace")


def _stdout_of(run, canaries) -> str:
    """What one run writes to stdout, by `sys.stdout` or by descriptor. Its failure is not measured."""
    stream = io.StringIO()
    with _descriptors() as reached, redirect_stdout(stream):
        try:
            run(canaries)
        except NotImplementedError:
            raise
        except Exception:
            pass
    return stream.getvalue() + reached[1]


def no_canary_on_sink_failure(run, canaries=CANARIES, logger_name: str = "", break_sink=None) -> None:
    """When a log line cannot be written, nothing on stderr or stdout may carry a secret.

    Both are read through `sys` and at file descriptor level, so a write to `sys.__stderr__`, to
    descriptor 2 or by a child process counts. A value that a run with working sinks also writes to
    stdout is the program's own output and is not counted there.

    With `logging.raiseExceptions` True, `Handler.handleError` writes the raw message and arguments
    to stderr, and the traceback in progress: inside an `except` block that holds the caught error's
    own text, even when the line logs only its type. `run(canaries)` drives one real operation. Its
    own failure is not what is measured. The failure says which writer printed the value.

    One product shape passes this and `log_reader.unlogged_handlers` together: keep the log call in
    the `except` block and give the handler its own `handleError` that writes no record text and no
    traceback. It can simply count:

        class QuietHandler(logging.StreamHandler):
            dropped = 0

            def handleError(self, record):
                self.dropped += 1
    """
    was_raise, stderr, stdout = logging.raiseExceptions, _ByWriter(), io.StringIO()
    logging.raiseExceptions = True
    try:
        with _every_level(logger_name), _broken_sinks(logger_name, break_sink) as (tried, unbroken, silenced):
            with _descriptors() as reached, redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    run(canaries)
                except NotImplementedError:
                    raise
                except Exception:
                    pass
    finally:
        logging.raiseExceptions = was_raise
    assert not unbroken, _cannot_break(unbroken)
    assert tried(), "the operation wrote no log line at DEBUG, so this check proved nothing"
    report, product = "".join(stderr.report), "".join(stderr.product) + reached[2]
    printed = stdout.getvalue() + reached[1]
    found = []
    if out := [c for c in canaries if c in printed]:
        with _every_level(logger_name):
            usual = _stdout_of(run, canaries)
        if out := [c for c in out if c not in usual]:
            found.append(f"planted values reached stdout when a line could not be written: {out}")
    if leaked := [c for c in canaries if c in report]:
        found.append(
            f"planted values reached stderr through logging's error report: {leaked}. Handler.handleError "
            "printed them with the traceback in progress, the message and its arguments. The usual fix: the "
            "product's handler gets its own handleError that writes no record text and no traceback"
        )
    if leaked := [c for c in canaries if c in product]:
        found.append(f"planted values reached stderr by the product's own write: {leaked}")
    assert not found, "; ".join(found)
    assert (report + product).strip() or silenced(), (
        "lines failed to be written and stderr is empty, so this check proved nothing"
    )


def survives_broken_sink(run, logger_name: str = "", break_sink=None):
    """A log sink that cannot write (disk full) must not fail the operation. Returns what `run()` returned.

    `logging.raiseExceptions` stays as the product set it.
    """
    with _every_level(logger_name), _broken_sinks(logger_name, break_sink) as (tried, unbroken, _):
        result = run()
    assert not unbroken, _cannot_break(unbroken)
    assert tried(), "the run wrote no log line, so this check proved nothing"
    return result


def stdout_is_protocol_only(
    argv: list[str],
    stdin: str,
    env: dict[str, str],
    timeout: float = 30.0,
    returncode: int = 0,
    *,
    canaries: tuple = (),
) -> list[dict]:
    """A stdio server at DEBUG writes only JSON-RPC 2.0 messages to stdout. Its log lines are on stderr.

    Runs the real entry point as a child, which must exit `returncode` and answer `stdin` with at
    least one message. Returns the parsed stdout messages.

    The child's stderr is judged too, where a protocol library's own lines also go: no input may
    forge a log line there, and none of `canaries`, each of which `stdin` must carry, may appear.
    Put `CANARIES` and `FORGED` in the requests, in a tool's name and arguments.
    """
    absent = [c for c in canaries if c not in stdin]
    assert not absent, f"stdin carries none of these canaries, so their absence proves nothing: {absent}"
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **env})  # fmt: skip
    messages = []
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        try:
            messages.append(json.loads(line))
        except json.JSONDecodeError:
            raise AssertionError(f"stdout holds a line that is not a protocol message: {line[:120]!r}") from None
    assert done.returncode == returncode, f"the server exited {done.returncode}: {done.stderr[-300:]}"
    assert done.stderr.strip(), "at DEBUG the server wrote nothing to stderr, so this check proved nothing"
    assert messages, "the server wrote no protocol message to stdout, so this check proved nothing"
    errors = done.stderr.splitlines()
    leaked = [x[:200] for x in errors if any(c in x for c in canaries)]
    assert not leaked, f"planted values reached the server's stderr: {leaked[:3]}"
    forged = [x[:200] for x in errors if x.startswith(FORGED[:23])]
    assert not forged, f"an input forged {len(forged)} log line(s) on the server's stderr: {forged[:3]}"
    odd = [m for m in messages if not (isinstance(m, dict) and m.get("jsonrpc") == "2.0")]
    assert not odd, f"stdout holds JSON that is no jsonrpc 2.0 message, such as a JSON log line: {str(odd[:1])[:120]}"
    return messages


def _hostile_lines(canary: str) -> str:
    """A client's handshake, then seven inputs a server cannot serve, each carrying the canary."""
    hello = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}},
    }  # fmt: skip
    ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    hostile = [
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": canary, "arguments": {"v": canary}}},
        {"jsonrpc": "2.0", "id": 4, "method": "prompts/get", "params": {"name": f"{canary}\n{FORGED}"}},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": f"file:///{canary}"}},
        {"jsonrpc": "2.0", "id": 3, "method": canary, "params": {"v": canary}},
        {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": canary}},
        {"jsonrpc": "2.0", "id": 999999, "result": {"v": canary}},
    ]
    return "".join(json.dumps(x) + "\n" for x in (hello, ready, *hostile)) + f"not json {canary}\n"


def sdk_text_stays_out(
    spawn,
    canary: str = CANARIES[0],
    *,
    quiet: bool = False,
    timeout: float = 30.0,
    settle: float = 1.0,
    returncode: int = 0,
) -> None:
    """What a client sends to a server that cannot serve it stays off the server's real stderr.

    A protocol library may log a request it cannot use, whole, on the root logger, where no level of
    the product's package stops it. `spawn()` starts the real server over stdio in a new process and
    returns its `subprocess.Popen`, with pipes for stdin and stderr, and for stdout when the server
    answers there. The check sends a handshake and seven hostile inputs, each carrying `canary`: a
    call of an unknown tool, a get of an unknown prompt whose name also holds a line break and a
    forged log line, a read of an unknown resource, an unknown method, a malformed notification, a
    reply nobody asked for and a line that is not JSON. A server may answer any of them with an
    error. No line of stderr may hold the canary or start with the forged text. It waits `settle` seconds, closes stdin and reads the child's
    stderr. An empty stderr proves nothing and is red, unless `quiet` says the server writes none.
    The child must exit `returncode`.

    A write into a pipe succeeds whether or not anybody reads it, so the run counts only on proof
    that the inputs were read. With a pipe for stdout that is a reply to the handshake or to the
    first input. With none, more than a pipe holds is written after the inputs, as one line of
    blanks with no end, and the whole of it must be taken within `timeout`.
    """
    child = spawn()
    try:
        assert child.stdin is not None and child.stderr is not None, "spawn() must give pipes for stdin and stderr"
        text = isinstance(child.stdin, io.TextIOBase)
        payload = _hostile_lines(canary)
        try:
            child.stdin.write(payload if text else payload.encode())
            child.stdin.flush()
        except OSError:
            raise AssertionError("the server closed its stdin before the inputs were sent") from None
        unread = child.stdout is None and not _taken(child, text, timeout)
        with suppress(subprocess.TimeoutExpired):
            child.wait(settle)  # closing stdin at once would cancel what is still being served
        try:
            answers, errors = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"the server did not exit within {timeout}s of its stdin closing") from None
    finally:
        _end(child)
        for pipe in (child.stdin, child.stdout, child.stderr):
            if pipe:
                with suppress(OSError):  # closing a dead child's pipe can report it broken
                    pipe.close()
    said = errors if isinstance(errors, str) else errors.decode("utf-8", "replace")
    leaked = [x[:200] for x in said.splitlines() if _leak_form(x, canary)]
    assert not leaked, f"text a client sent reached the server's stderr: {leaked[:3]}"
    forged = [x[:200] for x in said.splitlines() if x.startswith(FORGED[:23])]
    assert not forged, f"an input forged {len(forged)} log line(s) on the server's stderr: {forged[:3]}"
    assert not unread, (
        f"the server did not read what it was sent and exited {child.returncode}, so this check proved "
        f"nothing: {said[-300:]}"
    )
    assert child.returncode == returncode, f"the server exited {child.returncode}: {said[-300:]}"
    assert quiet or said.strip(), "the server wrote nothing to stderr, so this check proved nothing: see quiet="
    assert answers is None or _answered(answers), (
        "the server answered neither the handshake nor the first input on stdout, so nothing shows it read "
        "them and this check proved nothing"
    )


_MORE_THAN_A_PIPE = 1 << 20  # bytes: past the buffer of a pipe, so the write waits for the reader


def _taken(child, text: bool, timeout: float) -> bool:
    """Whether the child read more than a pipe holds off its stdin, which puts it past the inputs."""
    data = " " * _MORE_THAN_A_PIPE if text else b" " * _MORE_THAN_A_PIPE
    done: list[bool] = []

    def push():
        with suppress(OSError):  # a child that exits or closes its stdin breaks the pipe: not taken
            child.stdin.write(data)
            child.stdin.flush()
            done.append(True)

    writer = threading.Thread(target=push, daemon=True)
    writer.start()
    writer.join(timeout)
    if writer.is_alive():
        _end(child)  # it reads nothing: ending it frees the writer
        writer.join(5)
    return bool(done)


def _answered(output: str | bytes) -> bool:
    """Whether a JSON-RPC reply to request 1 or 2 is among the lines of a child's stdout."""
    for line in output.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue  # not a message: whether stdout may hold it is another check's question
        if isinstance(message, dict) and message.get("id") in (1, 2) and ("result" in message or "error" in message):
            return True
    return False


def library_loggers_stay_quiet(run, names=SERVER_LIBRARIES, logger_name: str = "") -> None:
    """At the package's DEBUG, no named library logger writes a record below WARNING.

    Set the logging up as the server does, then `run()` drives one real operation that goes through
    those libraries and succeeds. The levels stay as the program left them, save the package logger's,
    so a library logger left at DEBUG shows. The check cannot tell that the operation used a library:
    drive one that does.
    """
    _require_package(logger_name)
    package = logging.getLogger(logger_name)
    seen: list[str] = []
    product: list[str] = []

    def keep(record):
        if record.levelno < logging.WARNING:
            seen.append(f"{record.name} {record.levelname}: {_message(record)[:120]}")

    def own(_handler, record):
        if record.levelno <= logging.DEBUG and _in_tree(record.name, logger_name):
            product.append(record.name)

    was = package.level
    package.setLevel(logging.DEBUG)
    try:
        watched = [logging.getLogger(name) for name in names]
        with _attached(_Collect(keep), watched), _tapped(_product_handlers(logger_name), own):
            run()
    finally:
        package.setLevel(was)
    assert not seen, f"{len(seen)} record(s) below WARNING from library loggers, such as {seen[:3]}"
    assert product, "the operation wrote no DEBUG line of the product's own, so this check proved nothing"


_BARE_LOGGER = """
import logging, os
try:
    raise RuntimeError(os.environ["LOG_CANARY"])
except RuntimeError:
    logging.getLogger("bare.control").exception("call failed")
"""


def failed_call_text_stays_out(
    run_failing: list[str],
    canary: str = CANARIES[0],
    *,
    env: dict[str, str] | None = None,
    stdin: str = "",
    timeout: float = 30.0,
    returncode: int = 0,
    failed_marker: str = "",
) -> None:
    """A failed call leaves the exception's own text off the program's real stderr.

    A server framework may log it, with a traceback, on a logger of its own that a test runner's
    capture never sees. `run_failing` is the argv of a child that starts the real server, or its
    logging, and makes one call fail with the text in its `LOG_CANARY` variable. First a control
    child, a bare logger, shows that this text does print when nothing holds it back.
    `failed_marker`, a text the program's own failure line holds, is owed: without it a startup line
    alone would pass, and nothing would show that the call was reached.
    """
    assert failed_marker, "give failed_marker, a text the program's own failure line holds"
    planted = {**os.environ, **(env or {}), "LOG_CANARY": canary}
    control = subprocess.run([sys.executable, "-I", "-c", _BARE_LOGGER], capture_output=True, text=True,
                             timeout=timeout, env=planted)  # fmt: skip
    assert _leak_form(control.stderr, canary), (
        f"a bare logger did not print the text, so its absence would prove nothing: {control.stderr[-300:]}"
    )
    done = subprocess.run(run_failing, input=stdin, capture_output=True, text=True, timeout=timeout, env=planted)
    assert done.returncode == returncode, f"the program exited {done.returncode}: {done.stderr[-300:]}"
    assert done.stderr.strip(), "the program wrote nothing to stderr, so this check proved nothing"
    assert failed_marker in done.stderr, f"no line holds {failed_marker!r}, so the failed call was not seen"
    leaked = [x[:200] for x in done.stderr.splitlines() if _leak_form(x, canary)]
    assert not leaked, f"the failed call's text reached stderr: {leaked[:3]}"


def access_lines_go_through(handler_names, access_logger: str = "uvicorn.access") -> None:
    """Every handler a line of the access logger reaches is one the program set.

    Call it once the server has set its logging up. `handler_names` are the names the program gave
    its handlers, by `set_name` or in a `dictConfig`. A server's own handler, on that logger or on
    one above it, takes lines past the program's formatter and filters.
    """
    assert access_logger in _existing_loggers(), (
        f"there is no logger {access_logger}: set the server's logging up first, so this check proved nothing"
    )
    reached = _real_handlers(access_logger)
    assert reached, f"a line of {access_logger} reaches no handler at all"
    others = [repr(h) for h in reached if h.get_name() not in set(handler_names)]
    assert not others, f"lines of {access_logger} go past the program's handlers, through {others}"


def scrubber_is_linear(
    scrub,
    *,
    size: int = 1_000_000,
    seconds: float = 2.0,
    small: int = 1_000,
    large: int = 100_000,
    ratio: float = 200.0,
    shapes: dict[str, str] = HOSTILE_SHAPES,
) -> None:
    """A scrubber that rewrites log lines takes time in proportion to a line, whatever the line holds.

    Each shape is repeated to `small`, `large` and `size` characters and given to `scrub(text)`. The
    `large` run may cost at most `ratio` times the `small` one, and the `size` run at most `seconds`.
    Time is this thread's CPU time, so a loaded host does not count.
    """

    def cost(text: str, times: int) -> float:
        best = float("inf")
        for _ in range(times):
            start = time.thread_time()
            scrub(text)
            best = min(best, time.thread_time() - start)
        return best

    def filled(unit: str, length: int) -> str:
        return (unit * (length // len(unit) + 1))[:length]

    for name, unit in shapes.items():
        # The floor keeps a run too short to time from making any ratio look large.
        first = max(cost(filled(unit, small), 5), 1e-4)
        second = cost(filled(unit, large), 1)
        assert second <= first * ratio, (
            f"{name}: {large} characters took {second:.3f}s, over {ratio:g} times the {first:.4f}s of {small}"
        )
        third = cost(filled(unit, size), 1)
        assert third <= seconds, f"{name}: {size} characters took {third:.2f}s, over the {seconds:g}s bound"
