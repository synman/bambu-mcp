"""
daemon_port.py — Port resolution and PID/port file management for daemon mode.

When bambu-mcp runs as a streamable-http daemon (singleton), this module resolves
the daemon port from the configured chain, manages port and PID files for process
discovery, and provides liveness checks for stale PID cleanup.

Port resolution chain:
  1. BAMBU_MCP_PORT env var
  2. Default: 25099 (top of registered range 25000–25099)
  The port is fixed: if it is unavailable, startup fails (no scan).

Port/PID files:
  ~/.bambu-mcp/daemon.port — plain text integer, written atomically on start
  ~/.bambu-mcp/daemon.pid  — plain text integer, written on start

Usage:
  from daemon_port import resolve_port, write_port_file, write_pid_file
  from daemon_port import read_port_file, check_pid_alive, cleanup_files
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import tempfile
from pathlib import Path

log = logging.getLogger("bambu_mcp." + __name__)

_BAMBU_DAEMON_PORT_MIN = 25000
_BAMBU_DAEMON_PORT_MAX = 25099
_DEFAULT_DAEMON_PORT = 25099
# The default address the daemon binds; BAMBU_MCP_HOST overrides it (daemon_host).
# The availability probe must bind the same address — see _is_port_available.
DAEMON_HOST = "127.0.0.1"


def daemon_host() -> str:
    """The address to listen on: BAMBU_MCP_HOST, default this machine only."""
    return os.environ.get("BAMBU_MCP_HOST", "").strip() or DAEMON_HOST


_BAMBU_MCP_DIR = Path.home() / ".bambu-mcp"
_PORT_FILE = _BAMBU_MCP_DIR / "daemon.port"
_PID_FILE = _BAMBU_MCP_DIR / "daemon.pid"
_OWN_TASKS = Path("/proc/self/task")  # Linux: one entry per thread of this process, the main one included


def assert_registered_port(port: int) -> None:
    """Raise ValueError if port is outside the registered daemon range."""
    if not (_BAMBU_DAEMON_PORT_MIN <= port <= _BAMBU_DAEMON_PORT_MAX):
        raise ValueError(
            f"port {port} outside registered range "
            f"{_BAMBU_DAEMON_PORT_MIN}–{_BAMBU_DAEMON_PORT_MAX}"
        )

_daemon_mode: bool = False


def is_daemon_mode() -> bool:
    """Return True if the current process is running in daemon mode."""
    return _daemon_mode


def set_daemon_mode(enabled: bool = True) -> None:
    """Mark the current process as running in daemon mode."""
    global _daemon_mode
    _daemon_mode = enabled


def ensure_singleton() -> None:
    """Enforce that only one bambu-mcp HTTP daemon can run at a time.

    Checks the PID file for a live process. If one exists, raises
    RuntimeError — the caller must not proceed with startup.

    Raises:
        RuntimeError: If a live daemon process is already running.
    """
    pid = read_pid_file()
    # A new container reuses low numbers, so a file left by a killed run can name this process or one of its
    # threads. Linux answers a liveness check for a thread number too.
    own = pid == os.getpid() or (_OWN_TASKS / str(pid)).exists()
    if pid is not None and not own and check_pid_alive(pid):
        port = read_port_file()
        raise RuntimeError(
            f"bambu-mcp daemon already running (PID {pid}, port {port}). "
            f"Stop it first with: ./bambu-mcp-daemon.sh stop"
        )
    # Stale files from a dead process — clean up before proceeding.
    if read_pid_file() is not None or read_port_file() is not None:
        log.warning("ensure_singleton: cleaning up stale PID/port files from dead daemon")
        cleanup_files()


def resolve_port() -> int:
    """Resolve the daemon port from the configured chain.

    Singleton-safe: must only be called after ensure_singleton() has
    confirmed no live daemon is running. The port is fixed — there is no
    fallback scan. If the designated port is unavailable by something
    other than a live bambu-mcp daemon, startup fails with OSError.

    Resolution order:
      1. BAMBU_MCP_PORT env var
      2. Default: 25099

    Returns:
        The designated port for this daemon instance.

    Raises:
        OSError: If the designated port is not available.
    """
    port = _read_env_port() or _DEFAULT_DAEMON_PORT
    assert_registered_port(port)

    if not _is_port_available(port):
        raise OSError(
            f"bambu-mcp daemon: designated port {port} is unavailable. "
            f"Another process may be using it. Run: lsof -i :{port}"
        )

    log.info("resolve_port: using port %d", port)
    return port


def write_port_file(port: int) -> None:
    """Atomically write the daemon port to the port file."""
    assert_registered_port(port)
    _BAMBU_MCP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=_BAMBU_MCP_DIR, prefix=".port-")
    try:
        os.write(tmp_fd, f"{port}\n".encode())
        os.close(tmp_fd)
        os.replace(tmp_path, _PORT_FILE)
        log.info("write_port_file: wrote port %d to %s", port, _PORT_FILE)
    except Exception:
        os.close(tmp_fd) if not os.get_inheritable(tmp_fd) else None
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def read_port_file() -> int | None:
    """Read and validate the daemon port from the port file.

    Returns:
        The port number if the file exists and contains a valid registered port,
        or None if the file doesn't exist or contains an invalid value.
    """
    try:
        text = _PORT_FILE.read_text().strip()
        port = int(text)
        assert_registered_port(port)
        return port
    except (FileNotFoundError, ValueError) as exc:
        log.debug("no usable port file: %s", type(exc).__name__)
        return None


def write_pid_file() -> None:
    """Write the current process PID to the PID file."""
    _BAMBU_MCP_DIR.mkdir(parents=True, exist_ok=True)
    _PID_FILE.write_text(f"{os.getpid()}\n")
    log.info("write_pid_file: wrote PID %d to %s", os.getpid(), _PID_FILE)


def read_pid_file() -> int | None:
    """Read the PID from the PID file.

    Returns:
        The PID if the file exists and contains a valid integer, or None.
    """
    try:
        return int(_PID_FILE.read_text().strip())
    except (FileNotFoundError, ValueError) as exc:
        log.debug("no usable pid file: %s", type(exc).__name__)
        return None


def check_pid_alive(pid: int | None = None) -> bool:
    """Check if the process with the given PID is alive.

    Args:
        pid: Process ID to check.  If None, reads from the PID file.

    Returns:
        True if the process exists, False otherwise.
    """
    if pid is None:
        pid = read_pid_file()
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError) as exc:
        log.debug("pid is not alive or cannot be signalled: %s", type(exc).__name__)
        return False


def cleanup_files() -> None:
    """Remove port and PID files (called on clean shutdown)."""
    for path in (_PORT_FILE, _PID_FILE):
        try:
            path.unlink(missing_ok=True)
            log.info("cleanup_files: removed %s", path)
        except OSError as exc:
            log.warning("cleanup_files: failed to remove %s: %s", path, exc)


def cleanup_stale() -> bool:
    """Check for and clean up stale port/PID files from a dead daemon.

    Returns:
        True if stale files were cleaned up, False if the daemon is still alive
        or no files exist.
    """
    pid = read_pid_file()
    if pid is None:
        # No PID file — check for orphaned port file
        if _PORT_FILE.exists():
            log.warning("cleanup_stale: orphaned port file (no PID file)")
            cleanup_files()
            return True
        return False

    if check_pid_alive(pid):
        return False  # daemon is alive

    log.warning("cleanup_stale: PID %d is dead, cleaning up stale files", pid)
    cleanup_files()
    return True


# ── Internal helpers ─────────────────────────────────────────────────────────

def _read_env_port() -> int | None:
    """Read BAMBU_MCP_PORT env var."""
    val = os.environ.get("BAMBU_MCP_PORT")
    if val:
        try:
            port = int(val)
            assert_registered_port(port)
            return port
        except ValueError as exc:
            log.warning("_read_env_port: invalid BAMBU_MCP_PORT=%s: %s", val, exc)
    return None


def _is_port_available(port: int) -> bool:
    """Check if a port is available via socket.bind() probe.

    The probe binds exactly the address the daemon itself binds
    (DAEMON_HOST, see server.py) with SO_REUSEADDR set, mirroring uvicorn's
    own bind_socket(). Two facts decide that shape, both measured on
    macOS 2026-09-15:

    * Without SO_REUSEADDR a lingering TIME_WAIT entry from a client of the
      previous daemon instance makes bind() fail with EADDRINUSE for the
      TIME_WAIT duration even though the old LISTEN socket is long gone —
      that was the 5-failed-spawns-per-restart race under launchd.
    * With SO_REUSEADDR, a bind is refused only by a LISTEN on the SAME
      address: a wildcard probe succeeds past a 127.0.0.1-specific listener
      and a 127.0.0.1 probe succeeds past a wildcard listener. Either alone
      lets a real collision through to a later, noisier failure inside
      uvicorn, so the probe binds both shapes and the port is available only
      when both binds succeed. A TIME_WAIT entry blocks neither.
    """
    for host in ("", DAEMON_HOST):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
            except OSError as exc:
                log.debug("port is not available: %s", type(exc).__name__)
                return False
    return True
