"""No log grows for ever: black-box checks of the bound, and a reader of a shipped rotation config.

The bound has three numbers: `<PREFIX>_LOG_MAX_BYTES`, `<PREFIX>_LOG_KEEP` and
`<PREFIX>_LOG_MAX_DAYS`. Each check raises AssertionError with what it saw. Pick by who bounds the file:

- the program's own handler: `stays_bounded`, `ages_out`, `refuses_bad_values`
- a file several processes write, capped at start: `caps_at_start`
- a rotation config the repo ships: `config_bounds`, `rotation_lands_in_new_file`
- stderr under a supervisor whose unit the repo ships: `config_bounds`
- a file a supervisor redirects stdout and stderr into: `stream_stays_bounded`
- a folder or file per name, session or job: `folders_stay_bounded`

Every folder a check writes under must be in the system temp folder, or under the `allowed_root` the
caller passes. Nothing here knows any project. Standard library only, beside `log_checks.py`.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import NamedTuple

if __package__:
    from . import log_checks
else:
    import log_checks

steps = logging.getLogger(__name__)
_DAY = 86400


def _folder(named, allowed_root) -> Path:
    return log_checks.temp_path(
        named, allowed_root, "a folder", "a check must never fill or age a live log",
        "Point the program at tmp_path, or pass allowed_root=",
    )  # fmt: skip


def _files(folder: Path) -> list[Path]:
    """Every file under the folder. A link is left out: it is not the folder's own bytes."""
    return sorted(p for p in Path(folder).rglob("*") if p.is_file() and not p.is_symlink())


def _size(folder: Path) -> int:
    return sum(p.stat().st_size for p in _files(folder))


def _names(folder: Path) -> list[str]:
    return [str(p.relative_to(folder)) for p in _files(folder)]


def _beside(around: Path, folder: Path) -> set[str]:
    """Every file under `around` that is not in the log folder."""
    return {str(p) for p in _files(around) if not p.is_relative_to(folder)}


def stays_bounded(
    write_lines, folder, max_bytes: int, keep: int, *, logs: int = 1, times: int = 3, allowed_root=None, watch=None
) -> None:
    """Drive the real writer past the cap several times over: the folder stays under the bound.

    `write_lines(lines)` writes each text of a list as one log line, through the program's own
    handler, with the level at DEBUG. `folder` holds its log files and nothing else. `logs` is how
    many log files it keeps. The bound is `logs * (keep + 1)` files of `max_bytes` each, counted
    as they are on disk, so a gzipped file counts at its packed size.

    No new file may appear beside the folder: one that moves old files away bounds nothing. `watch`
    is the whole temp root the program may write under, the folder's parent when it is not given.
    """
    folder = _folder(folder, allowed_root).resolve()
    around = folder.parent if watch is None else _folder(watch, allowed_root).resolve()
    shared = {Path(p).resolve() for p in (tempfile.gettempdir(), "/tmp")}
    assert watch is not None or around not in shared, (
        f"{folder} lies directly in {around}, which every process shares: give a folder one level deeper, "
        "such as tmp_path / 'logs', or pass watch="
    )
    before = _beside(around, folder)
    most_files = logs * (keep + 1)
    most_bytes = most_files * max_bytes
    width = max(16, min(200, max_bytes // 8))
    batch = max(1, max_bytes // (2 * width))
    total = (keep + 1) * max_bytes * times * logs
    written = peak = 0
    while written < total:
        # random text, so that compression cannot hide a file that was never removed
        lines = [os.urandom(width // 2).hex() for _ in range(batch)]
        write_lines(lines)
        written += sum(map(len, lines))
        files, size = _files(folder), _size(folder)
        peak = max(peak, size)
        assert len(files) <= most_files, f"{len(files)} files where the bound is {most_files}: {_names(folder)}"
        assert size <= most_bytes, f"{size} bytes where the bound is {most_bytes}: {_names(folder)}"
    assert peak >= max_bytes // 2, (
        f"proved nothing: {written} bytes were handed to the writer and the folder never held more than "
        f"{peak}. Do the lines land in {folder}, and at this level?"
    )
    moved = sorted(_beside(around, folder) - before)
    assert not moved, f"files appeared outside {folder}, where nothing bounds them: {moved[:5]}"
    steps.debug("wrote %d bytes, the folder peaked at %d", written, peak)


def _rotated(folder: Path, current: set[str]) -> list[Path]:
    """The files that are not live ones, oldest first. A tie goes to the higher number as the older."""
    found = [p for p in _files(folder) if p.name not in current]
    return sorted(sorted(found, key=lambda p: p.name, reverse=True), key=lambda p: p.stat().st_mtime_ns)


def _set_age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def ages_out(start, folder, max_days: int, *, current, fill, rotate, tick, allowed_root=None) -> None:
    """A rotated file older than `max_days` is deleted, and a newer one stays.

    `current` is the name of the live log file, or a tuple of names. `fill()` makes the real writer
    rotate three times or more. Then, for each of these in turn, the check ages every rotated file
    but the newest past the limit, calls it, and reads the folder:

    - `start()`: the program starts, or starts again
    - `rotate()`: the running writer does one rotation, with no restart
    - `tick()`: the running writer's clock moves on one day and it writes one short line

    `rotate` and `tick` are None only for a program that lives for one event. `max_days` is the age
    the program is set to, 3 or more, so that a file half that old stays through a day's tick.
    """
    folder = _folder(folder, allowed_root)
    assert max_days >= 3, "set the program's age to 3 days or more for this check"
    live = {current} if isinstance(current, str) else set(current)
    for stage, step in (("a start", start), ("a rotation", rotate), ("the daily tick", tick)):
        if step is None:
            continue
        fill()
        found = _rotated(folder, live)
        assert len(found) >= 3, (
            f"before {stage}: fill() must leave 3 rotated files or more, set the kept count to 3 or more: "
            f"{_names(folder)}"
        )
        *old, new = found
        for path in old:
            _set_age(path, (max_days + 1) * _DAY)
        _set_age(new, max_days * _DAY / 2)
        kept = new.stat().st_ino
        step()
        cutoff = time.time() - max_days * _DAY
        left = [p.name for p in _files(folder) if p.name not in live and p.stat().st_mtime < cutoff]
        assert left == [], f"at {stage}, files older than {max_days} days were not deleted: {left}"
        assert kept in {p.stat().st_ino for p in _files(folder)}, f"at {stage}, a file newer than the age was deleted"


def refuses_bad_values(read, setting: str, default: int, *, logger_name: str = "", good: int = 7) -> None:
    """0, a negative number, a fraction and text each give the default and one WARNING line.

    `read()` returns the value the program would use, read afresh from the environment. The check
    sets `setting` and puts it back. A good value is taken with no warning, so a program that never
    reads the setting is caught.
    """
    before = os.environ.get(setting)

    def use(raw: str):
        os.environ[setting] = raw
        with log_checks.rendered(logger_name, "%(levelname)s %(message)s", logging.WARNING) as stream:
            value = read()
        return value, stream.getvalue().splitlines()

    try:
        value, lines = use(str(good))
        assert value == good and lines == [], f"{setting}={good} gave {value!r} and {lines}"
        for raw in ("0", "-1", "1.5", "ten"):
            value, lines = use(raw)
            assert value == default, f"{setting}={raw} gave {value!r}, not the default {default}"
            said = len(lines) == 1 and lines[0].startswith("WARNING ") and setting in lines[0]
            assert said, f"{setting}={raw} owes one WARNING line that names it: {lines}"
    finally:
        if before is None:
            os.environ.pop(setting, None)
        else:
            os.environ[setting] = before


def _content(path: Path) -> bytes:
    data = path.read_bytes()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def caps_at_start(
    start, path, max_bytes: int, keep: int, max_days: int, *, allowed_root=None, ignore: tuple[str, ...] = ()
) -> None:
    """For a file several processes write: a start moves a full file aside, and count and age hold.

    `start()` is one start of the program that caps the file at `path`. It may pass the cap between
    starts, so nothing here judges it while it runs. `keep` is 2 or more. The folder of `path` holds
    its log files and nothing else, but for the files `ignore` names.

    `ignore` is exact file names, never a pattern, for a file the rotation leaves beside the log on
    purpose and never writes to, such as a lock file. Such a file is not counted as an old log. It
    must stay empty: one that holds a byte after any start fails the check. One that no start ever
    makes fails it too, so a name that is no longer true cannot stay listed.
    """
    path = Path(path)
    folder = _folder(path.parent, allowed_root)
    assert keep >= 2, "set the kept count to 2 or more for this check"
    assert not isinstance(ignore, str) and path.name not in ignore, "ignore is a tuple of other files' exact names"
    assert all(name and Path(name).name == name for name in ignore), "ignore holds file names, not paths"
    path.parent.mkdir(parents=True, exist_ok=True)
    plain_start = start

    def start() -> None:
        plain_start()
        grown = [name for name in ignore if (folder / name).exists() and (folder / name).stat().st_size]
        assert grown == [], f"an ignored file must stay empty and these hold bytes: {grown}"

    def others() -> list[Path]:
        return [p for p in _files(folder) if p.name != path.name and p.name not in ignore]

    small = b"small\n"
    path.write_bytes(small)
    start()
    assert others() == [] and path.read_bytes().startswith(small), "a file under the cap was moved aside"
    for turn in range(keep + 3):
        full = f"round {turn} ".encode() + os.urandom(max_bytes).hex().encode()[: max_bytes + 100] + b"\n"
        path.write_bytes(full)
        start()
        assert not path.exists() or path.stat().st_size < max_bytes, "a full file was not moved aside at start"
        assert any(_content(p) == full for p in others()), f"the full file was not kept whole: {_names(folder)}"
        assert len(others()) <= keep, f"{len(others())} old files where {keep} are kept: {_names(folder)}"
    found = _rotated(folder, {path.name, *ignore})
    assert len(found) >= 2, f"the kept count is {keep} and only one old file is left: {_names(folder)}"
    *old, new = found
    for one in old:
        _set_age(one, (max_days + 1) * _DAY)
    _set_age(new, max_days * _DAY / 2)
    kept = new.stat().st_ino
    start()
    cutoff = time.time() - max_days * _DAY
    left = [p.name for p in others() if p.stat().st_mtime < cutoff]
    assert left == [], f"files older than {max_days} days were not deleted at start: {left}"
    assert kept in {p.stat().st_ino for p in others()}, "a file newer than the age was deleted"
    never = [name for name in ignore if not (folder / name).exists()]
    assert never == [], f"an ignored file was never made, so drop it from the list: {never}"


def _rename_and_create(path: Path) -> None:
    """One rotation as logrotate and newsyslog do it by default."""
    os.replace(path, path.with_name(path.name + ".1"))
    path.touch()


def rotation_lands_in_new_file(write_line, path, rotate=None, *, allowed_root=None) -> None:
    """After a rotation that another program did, the next line lands in the new file.

    `write_line(text)` writes one line through the program's own handler. `rotate(path)` does one
    rotation as the shipped config does it. The default renames the file aside and creates a new
    empty one. A handler that keeps the old file open writes on into the renamed file, where no
    count of the folder sees it grow.
    """
    path = Path(path)
    _folder(path.parent, allowed_root)
    before, after = ("rotation-probe-" + os.urandom(8).hex() for _ in range(2))
    write_line(before)
    assert path.is_file() and before.encode() in path.read_bytes(), f"the writer does not write {path}"
    (rotate or _rename_and_create)(path)
    write_line(after)
    assert path.is_file() and after.encode() in path.read_bytes(), (
        f"the line written after the rotation is not in {path}: the program still holds the old file"
    )


def _raw_chunk(turn: int, size: int) -> bytes:
    """`size` bytes of plain lines, the last one marked with the round."""
    last = f"stream-raw {turn} {os.urandom(4).hex()}\n".encode()
    filler = bytearray(os.urandom(size // 2 + 1).hex().encode()[: max(size - len(last), 0)])
    filler[63::64] = b"\n" * len(filler[63::64])
    filler[-1:] = b"\n" if filler else b""
    return bytes(filler) + last


def stream_stays_bounded(start, path, max_bytes: int, *, kept: int = 1, times: float = 3.0, parts: int = 8,
                         slack: int = 4096, allowed_root=None) -> None:  # fmt: skip
    """The file a supervisor redirects a job's stdout and stderr into stays bounded, whatever name the job is told.

    `path` stands for that file, in a temp folder of its own that exists. One descriptor, open for
    append through the whole check, is the supervisor's. Each round writes a raw chunk to it, as a
    traceback or a child's output would, then calls `start(stream)`: one run of the real job entry with
    stdout and stderr both on `stream`, waited for. `kept` is how many old copies may stay: every
    other file that appears in the folder and is not empty counts as one, whatever its name. The
    rounds go on until the file was cut `kept + 1` times, one more than the copies kept, so a job
    that deletes no old copy is seen whatever `kept` is.

    The one descriptor is the one a job that keeps running has. So a job that renames the file aside
    reads red here, even under a supervisor that opens the file anew at each start: copy, then empty.
    Not seen: a copy moved to another folder, and a child the job leaves writing after it ends.
    """
    path = Path(path)
    folder = _folder(path.parent, allowed_root)
    assert not path.is_symlink(), f"{path} is a link: the check would write through it"
    there_before = set(_files(folder))
    assert parts >= 2, f"parts is {parts}: give 2 or more, so that no one round fills the cap"
    assert times >= 2, f"times is {times}: give 2 or more, so that the cap is passed more than once"
    step = max_bytes // parts
    bound = max_bytes + step + slack
    need = kept + 1
    most_rounds = max(int(times * parts) + 1, need * (parts + 2))
    written = turn = cuts = 0
    with path.open("ab") as stream:
        while (written < times * max_bytes or cuts < need) and turn < most_rounds:
            turn += 1
            before = path.stat().st_size if path.exists() else 0
            chunk = _raw_chunk(turn, step)
            stream.write(chunk)
            stream.flush()
            written += len(chunk)
            start(stream)
            there = path.stat() if path.exists() else None
            size = there.st_size if there else 0
            assert size <= bound, (
                f"{path} holds {size} bytes after round {turn} where the bound is {bound}: the job does not bound "
                "the file its stdout and stderr go into"
            )
            assert there and os.path.samestat(there, os.fstat(stream.fileno())), (
                f"the job moved the log aside in round {turn}: the supervisor's stream still writes to the old "
                f"file, so every later line is lost to {path} and the old file grows unseen"
            )
            cuts += size < before + len(chunk)
    copies = [p for p in _files(folder) if p != path and p not in there_before and p.stat().st_size]
    names = [p.name for p in copies]
    assert len(copies) <= kept, f"{len(copies)} old copies where {kept} are kept: {names}"
    total = sum(p.stat().st_size for p in [path, *copies])
    most = (kept + 1) * bound
    assert total <= most, f"{total} bytes where the bound is {most}: {[path.name, *names]}"
    assert cuts, (
        f"the cap was never reached or never acted on: {path} was not once emptied or cut in {turn} rounds, "
        "so this run proved nothing"
    )
    assert cuts >= need, (
        f"{path} was cut {cuts} times in {turn} rounds where {need} cuts are needed to see an old copy deleted "
        f"with {kept} kept, so this run proved nothing about old copies"
    )
    steps.debug("the stream file was cut %d times in %d rounds", cuts, turn)


def folders_stay_bounded(make_one, root, *, max_count: int | None = None, max_days: int | None = None,
                         allowed_root=None) -> None:  # fmt: skip
    """A folder or file made per name, session or job: their number is capped, or they age out.

    `make_one(name)` is the program's own way to start the log of one new name under `root`. A cap
    on each folder does not bound the number of folders. Give the limit, or both limits, that the
    program is set to.
    """
    root = _folder(root, allowed_root)
    assert max_count or max_days, "give max_count, max_days or both"
    turns = 3 * max_count if max_count else 3
    newest: set = set()
    last: set = set()
    for turn in range(turns):
        had = set(root.iterdir())
        make_one(f"name-{turn}")
        made = list(root.iterdir())
        newest = set(made) - had or newest
        if max_days and max_count != 1:
            # every entry so far is young: with no cap all of them stay, under a cap the last one does
            owed = had if not max_count else last
            assert owed <= set(made), "an entry newer than the age was deleted when a new name was made"
        last = set(made) - had
        assert made, f"proved nothing: make_one left nothing under {root}"
        if max_count:
            assert len(made) <= max_count, f"{len(made)} entries under {root} where the cap is {max_count}"
    if max_days:
        old = list(root.iterdir())
        # one young entry must stay, unless a cap of one leaves no room for it
        young = max(newest or old, key=lambda p: (p.stat().st_mtime_ns, p.name)) if max_count != 1 else None
        young = young if len(old) > 1 else None
        for entry in old:
            age = max_days / 2 if entry == young else max_days + 1
            for path in [*_files(entry), entry] if entry.is_dir() else [entry]:
                _set_age(path, age * _DAY)
        kept = young.stat().st_ino if young else None
        make_one("name-new")
        cutoff = time.time() - max_days * _DAY
        left = sorted(p.name for p in root.iterdir() if p.stat().st_mtime < cutoff)
        assert left == [], f"entries older than {max_days} days were not deleted: {left}"
        assert list(root.iterdir()), "the new entry was deleted with the old ones"
        assert kept is None or kept in {p.stat().st_ino for p in root.iterdir()}, (
            "an entry newer than the age was deleted"
        )


# --- a shipped rotation config ------------------------------------------------------------------------


class Bounds(NamedTuple):
    """What one stanza, line or service bounds. A value is the text the config gives, None when absent."""

    paths: tuple[str, ...]
    size: str | None
    count: str | None
    age: str | None
    compress: bool
    missing: tuple[str, ...]


def _bounds(paths, size, count, age, compress) -> Bounds:
    held = {"size": size, "count": count, "age": age, "compress": compress}
    return Bounds(tuple(paths), size, count, age, bool(compress), tuple(k for k, v in held.items() if not v))


def _positive(value: str | None) -> str | None:
    """The value when it starts with a number above 0, else nothing."""
    return value if value and re.match(r"0*[1-9]", value) else None


_SCHEDULES = {"hourly", "daily", "weekly", "monthly", "yearly"}
_SCRIPTS = {"postrotate", "prerotate", "firstaction", "lastaction", "preremove"}


def _logrotate(text: str) -> list[Bounds]:
    found, common, stanza, paths, waiting, script = [], {}, None, [], [], False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if script:
            script = line != "endscript"
            continue
        if not line:
            continue
        if line.endswith("{"):
            paths = waiting + line[:-1].split()
            stanza, waiting = dict(common), []
            continue
        if line == "}" and stanza is not None:
            found.append(_bounds(
                [p.strip('"') for p in paths], stanza.get("size"), stanza.get("count"), stanza.get("age"),
                stanza.get("compress"),
            ))  # fmt: skip
            stanza = None
            continue
        if line.startswith(("/", '"')) and stanza is None:
            waiting += line.split()
            continue
        word, _, value = line.replace("=", " ").partition(" ")
        value, into = value.strip(), common if stanza is None else stanza
        if word in _SCRIPTS:
            script = True
        elif word in ("size", "maxsize"):
            into["size"] = _positive(value)
            into["by_size"] = word == "size"
        elif word in _SCHEDULES and into.pop("by_size", False):
            into.pop("size", None)  # the later of `size` and a schedule wins, so the size cap is gone
        elif word == "rotate":
            into["count"] = _positive(value)
        elif word == "maxage":
            into["age"] = _positive(value)
        elif word in ("compress", "nocompress"):
            into["compress"] = word == "compress"
    return found


def _newsyslog(text: str) -> list[Bounds]:
    """`path [owner:group] mode count size when flags ...`, size in KB. `when` times the age: there is no other."""
    found = []
    for raw in text.splitlines():
        fields = raw.split("#", 1)[0].split()
        if len(fields) < 5 or fields[0].startswith("<"):
            continue
        rest = fields[1:]
        if ":" in rest[0] or not rest[0].isdigit():
            rest = rest[1:]
        if len(rest) < 4:
            continue
        _mode, count, size, when, *more = rest
        count, when_given = _positive(count), when != "*"
        flags = more[0] if more and not more[0].startswith("/") else ""
        age = f"{count} rotations at {when}" if count and when_given else None
        found.append(_bounds([fields[0]], _positive(size), count, age, set(flags.upper()) & set("JXYZ")))
    return found


def _journald(text: str) -> list[Bounds]:
    """A journald drop-in. The journal keeps no file count: its size cap holds that."""
    section, held = "", {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
        elif section == "[Journal]" and "=" in line and not line.startswith(("#", ";")):
            key, _, value = line.partition("=")
            held[key.strip()] = value.strip()
    if not held:
        return []
    compress = held.get("Compress", "yes").lower() not in ("no", "false", "0", "off")
    size, age = _positive(held.get("SystemMaxUse")), _positive(held.get("MaxRetentionSec"))
    return [_bounds((), size, "none, by journald", age, compress)]


def covers(one: Bounds, log_path: str) -> bool:
    """Whether a stanza or line of a shipped config names this log, by its whole path. A glob counts."""
    target = PurePosixPath(log_path)
    return any(path.startswith("/") and target.match(path) for path in one.paths)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


# A small reader of the YAML a compose file uses: block and flow mappings, anchors, aliases and `<<:`.
_FLOW = re.compile(r""""[^"]*"|'[^']*'|[{}\[\],]|:(?=[\s"'{\[*]|$)|(?:[^{}\[\],:"']|:(?![\s"'{\[*]|$))+""")


def _yaml_lines(text: str) -> list[str]:
    """The lines that hold something, a flow mapping that spans several of them joined into one."""
    found, held = [], ""
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()
        if not line.strip() or line == "---":
            continue
        held = f"{held} {line.strip()}" if held else line
        bare = re.sub(r""""[^"]*"|'[^']*'|\$\{[^}]*\}""", "", held)
        if bare.count("{") + bare.count("[") <= bare.count("}") + bare.count("]"):
            found.append(held)
            held = ""
    return [*found, held] if held else found


def _merge(held: dict, merged) -> dict:
    """`<<:` is shallow: a key written here wins whole, and an earlier mapping of the list wins."""
    for more in merged if isinstance(merged, list) else [merged]:
        if isinstance(more, dict):
            for key, value in more.items():
                held.setdefault(key, value)
    return held


def _flow(tokens: list[str], anchors: dict):
    """One value of a flow collection, taken off the front of `tokens`."""
    token = tokens.pop(0).strip() if tokens else ""
    if token in ("{", "["):
        close, items, held, merged = "}" if token == "{" else "]", [], {}, []
        while tokens and tokens[0].strip() != close:
            if tokens[0].strip() in ("", ",", ":"):
                tokens.pop(0)
            elif token == "[":
                items.append(_flow(tokens, anchors))
            else:
                key = tokens.pop(0).strip().strip("\"'")
                while tokens and tokens[0].strip() in ("", ":"):
                    tokens.pop(0)
                value = _flow(tokens, anchors)
                if key == "<<":
                    merged.append(value)
                else:
                    held[key] = value
        del tokens[:1]
        for more in merged:
            _merge(held, more)
        return items if token == "[" else held
    if token.startswith("&"):
        name, _, rest = token[1:].partition(" ")
        value = rest.strip().strip("\"'") if rest.strip() else _flow(tokens, anchors)
        anchors[name] = value
        return value
    if token.startswith("*"):
        return anchors.get(token[1:])
    return token.strip("\"'")


def _block(lines: list[str], anchors: dict):
    """A block mapping as a dict. A sequence, or nothing, is None."""
    if not lines or lines[0].strip().startswith("-"):
        return None
    base, held, merged, at = _indent(lines[0]), {}, [], 0
    while at < len(lines):
        end = at + 1
        while end < len(lines) and _indent(lines[end]) > base:
            end += 1
        line, children, at = lines[at], lines[at + 1 : end], end
        found = re.match(r"""("[^"]*"|'[^']*'|[^\s:-][^:]*?|<<)\s*:(?:\s+(.*))?$""", line.strip())
        if _indent(line) != base or not found:
            continue
        key, rest = found[1].strip("\"'"), (found[2] or "").strip()
        anchor = re.match(r"&([\w.-]+)\s*", rest)
        rest = rest[anchor.end() :] if anchor else rest
        value = _flow(_FLOW.findall(rest), anchors) if rest else _block(children, anchors)
        if anchor:
            anchors[anchor[1]] = value
        if key == "<<":
            merged.append(value)
        else:
            held[key] = value
    for more in merged:
        _merge(held, more)
    return held


def _compose(text: str) -> list[Bounds]:
    """One result per service, from its `logging:` block, with anchors and `<<:` as YAML merges them."""
    services = (_block(_yaml_lines(text), {}) or {}).get("services")
    found = []
    for name, service in services.items() if isinstance(services, dict) else []:
        logs = service.get("logging") if isinstance(service, dict) else None
        logs = logs if isinstance(logs, dict) else {}
        options = logs.get("options") if isinstance(logs.get("options"), dict) else {}
        held = {key: value for key, value in options.items() if isinstance(value, str)}
        driver = logs.get("driver")
        capped = driver in ("json-file", "local")
        # `json-file` compresses only when told to; `local` compresses unless told not to
        compress = held.get("compress", "true" if driver == "local" else "").lower() == "true"
        found.append(_bounds(
            [name],
            _positive(held.get("max-size")) if capped else None,
            _positive(held.get("max-file")) if capped else None,
            "none, by driver" if capped else None,
            capped and compress,
        ))  # fmt: skip
    return found


_PARSERS = {"logrotate": _logrotate, "newsyslog": _newsyslog, "journald": _journald, "compose": _compose}


def config_bounds(text: str, kind: str) -> list[Bounds]:
    """What a shipped rotation config bounds: `kind` is logrotate, newsyslog, journald or compose.

    One result per stanza, line or service, each with the paths it covers and what is `missing` of
    size, count, age and compress. A `json-file` or `local` compose block has no age by design, so its
    age reads `none, by driver` and is no miss. Both must spell `max-size` and `max-file`. `json-file`
    must spell `compress: "true"`; `local` compresses unless it spells `compress: "false"`. A service
    with neither driver misses all four. A config that
    holds nothing to read raises: it bounds nothing.
    """
    found = _PARSERS[kind](text)
    assert found, f"no {kind} rotation entry was found in the config: it bounds nothing"
    return found
