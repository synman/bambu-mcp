"""tools/_guards.py — Shared safety guards for MCP tools and HTTP routes."""

from __future__ import annotations

import logging
import time

log = logging.getLogger("bambu_mcp." + __name__)


def check_active_print_guard(printer, name: str, operation: str) -> dict | None:
    """Return an error dict if the printer is actively printing; None if safe.

    Blocks when gcode_state is RUNNING or PREPARE — these states indicate the
    printer is executing toolpath moves or preparing to do so.  Sending
    disruptive commands (GCode injection, tool swaps, filament changes, new
    print jobs) during these states risks toolhead crashes, failed prints, or
    hardware damage.

    Args:
        printer: BambuPrinter instance (already resolved from session_manager).
        name: Human-readable printer name (for error messages).
        operation: Short description of the blocked operation (for error messages).

    A printer whose state cannot be read is blocked too: the guard never assumes it is idle.

    Returns:
        dict with "error" key if blocked, or None if the operation may proceed.
    """
    try:
        state = printer.printer_state
        gcode_state = getattr(state, "gcode_state", None) or ""
    except Exception as exc:
        # A guard that cannot read the state does not know the printer is idle, so it blocks.
        log.warning("active_print_guard: BLOCKED %s on '%s', printer state unreadable: %s",
                    operation, name, type(exc).__name__)
        return {
            "error": (
                f"Blocked: the state of '{name}' could not be read, so it may be printing. "
                f"{operation} is not safe while a print is active. Check the connection and try again."
            ),
        }

    if gcode_state.upper() in ("RUNNING", "PREPARE"):
        log.warning(
            "active_print_guard: BLOCKED %s on '%s' — gcode_state=%s",
            operation, name, gcode_state,
        )
        return {
            "error": (
                f"Blocked: '{name}' is currently {gcode_state}. "
                f"{operation} is not safe while a print is active. "
                "Wait for the print to finish, pause it first, or cancel it."
            ),
        }
    return None


CONFIRM_S = 15.0    # how long a tool watches the printer's own reports for the change it asked for


def confirm_state(printer, wanted: tuple[str, ...], timeout: float | None = None) -> tuple[bool, str]:
    """Watch the printer's reports until it is in one of the wanted states: (True, state), else (False, last state)."""
    stop = time.monotonic() + (CONFIRM_S if timeout is None else timeout)
    while True:
        state = (getattr(getattr(printer, "printer_state", None), "gcode_state", None) or "").upper()
        if state in wanted or time.monotonic() >= stop:
            return state in wanted, state or "unknown"
        time.sleep(0.5)


def confirmed_words(printer, wanted: tuple[str, ...]) -> str:
    """The sentence a control tool adds to its reply: what the printer itself reported after the command."""
    ok, state = confirm_state(printer, wanted)
    if ok:
        return f"Confirmed: it reports {state}."
    return f"NOT confirmed: after {CONFIRM_S:g} s it still reports {state}. Read get_print_progress before you call it done."
