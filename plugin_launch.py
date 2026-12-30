"""Launcher for bambu-mcp as a Claude Code plugin.

Starts server.py over stdio from a virtual environment under the plugin data folder. The venv
gets the dependencies listed in pyproject.toml, never the plugin root itself, so nothing is
written into the plugin folder; the server runs from the root. The venv is rebuilt when the
pyproject.toml version changes, under a lock file in the data folder, so two starts at once do not
build over each other. A server still running from the old venv is not protected from that rebuild.
Standard library only. Once the server starts this process
speaks MCP over stdout, so it writes nothing to stdout: every message and all pip output go to
stderr.
The plugin's Mode setting decides local or remote. Local mode is never a fallback: with no Mode
set, a Server address picks remote, and with neither set the launcher stops and starts nothing.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSION_MARKER = ".bambu-mcp-version"
LOCK_NAME = "install.lock"
NEWER_PYTHONS = ("python3.13", "python3.12", "python3.14")


def read_version(root: Path) -> str:
    import tomllib

    with (root / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def read_dependencies(root: Path) -> list[str]:
    import tomllib

    with (root / "pyproject.toml").open("rb") as fh:
        return list(tomllib.load(fh)["project"].get("dependencies", []))


def find_python(version_info=sys.version_info, which=shutil.which) -> str | None:
    if version_info[:2] >= (3, 12):
        return None
    for name in NEWER_PYTHONS:
        found = which(name)
        if found:
            return found
    raise SystemExit("bambu-mcp needs Python 3.12 or later; none was found on PATH")


def data_dir(argv, environ) -> Path:
    if "--data" in argv:
        i = argv.index("--data")
        if i + 1 < len(argv) and argv[i + 1]:
            return Path(argv[i + 1])
    value = environ.get("CLAUDE_PLUGIN_DATA", "")
    if value:
        return Path(value)
    raise SystemExit("bambu-mcp: no plugin data folder; set CLAUDE_PLUGIN_DATA or pass --data <folder>")


def _venv_python(venv: Path) -> Path:
    return venv / "bin" / "python3"


def needs_install(data: Path, version: str) -> bool:
    venv = data / "venv"
    marker = venv / VERSION_MARKER
    if not _venv_python(venv).exists() or not marker.exists():
        return True
    return marker.read_text(encoding="utf-8") != version


@contextlib.contextmanager
def _install_lock(data: Path):
    """One install at a time per data folder: a second start waits here for the first."""
    import fcntl

    data.mkdir(parents=True, exist_ok=True)
    with (data / LOCK_NAME).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def ensure_venv(root: Path, data: Path, version: str, run=subprocess.run) -> Path:
    python = _venv_python(data / "venv")
    if not needs_install(data, version):
        return python
    with _install_lock(data):
        if needs_install(data, version):
            _build_venv(root, data, version, run)
    return python


def _build_venv(root: Path, data: Path, version: str, run) -> None:
    venv = data / "venv"
    python = _venv_python(venv)
    dependencies = read_dependencies(root)
    if not dependencies:
        raise SystemExit("bambu-mcp: pyproject.toml lists no dependencies to install")
    if venv.exists():
        shutil.rmtree(venv)
    made = run([sys.executable, "-m", "venv", str(venv)], stdout=sys.stderr)
    if made.returncode != 0:
        raise SystemExit(f"bambu-mcp: could not create the virtual environment in {venv}")
    installed = run(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", *dependencies],
        stdout=sys.stderr,
    )
    if installed.returncode != 0:
        raise SystemExit("bambu-mcp: pip install failed; the next start tries again")
    (venv / VERSION_MARKER).write_text(version, encoding="utf-8")


def _server_args(argv: list[str]) -> list[str]:
    """Drop the launcher's own --data flag so the server sees only its arguments."""
    out = []
    rest = iter(argv)
    for arg in rest:
        if arg == "--data":
            next(rest, None)
            continue
        out.append(arg)
    return out


def remote_url(environ) -> str:
    """The server address the user gave the plugin, or empty when none was given."""
    value = (environ.get("BAMBU_MCP_REMOTE_URL") or "").strip()
    return "" if "${" in value else value


def launch_mode(environ) -> str:
    """Return "local" or "remote" from the Mode setting, or stop with a message."""
    mode = (environ.get("BAMBU_MCP_MODE") or "").strip().lower()
    if "${" in mode:
        mode = ""
    address = remote_url(environ)
    if mode == "local":
        return "local"
    if address and mode in ("", "remote"):
        return "remote"
    if mode == "remote":
        raise SystemExit("bambu-mcp: Mode is remote but no Server address is set. Set the plugin's Server address.")
    if mode == "":
        raise SystemExit(
            "bambu-mcp: no Mode is set. Set the plugin's Mode to local to run the printer server on this "
            "computer, or set a Server address to use a server that already runs."
        )
    raise SystemExit("bambu-mcp: Mode must be local or remote.")


def main(argv=None, environ=None, execv=os.execv) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    environ = os.environ if environ is None else environ
    if launch_mode(environ) == "remote":
        if "--setup" in argv:
            print("bambu-mcp: remote mode, nothing to set up", file=sys.stderr)
            return 0
        import remote_bridge

        return remote_bridge.main(environ=environ)
    newer = find_python(sys.version_info, shutil.which)
    if newer is not None:
        execv(newer, [newer, str(Path(__file__).resolve()), *argv])
        return 0
    data = data_dir(argv, environ)
    python = ensure_venv(ROOT, data, read_version(ROOT))
    if "--setup" in argv:
        print("bambu-mcp: ready", file=sys.stderr)
        return 0
    execv(str(python), [str(python), str(ROOT / "server.py"), *_server_args(argv)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
