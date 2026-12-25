"""
local_prompt.py — ask the person at this computer for a printer's access code.

The window opens on the computer the server runs on, so the code travels from that keyboard
into the credential store and is never part of an MCP request or response.

The window runs in a child process: Tk has to own its thread for its whole life, and a child
keeps this server's stdin/stdout (the MCP channel when run over stdio) untouched.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys

log = logging.getLogger("bambu_mcp." + __name__)

DEFAULT_TIMEOUT = 300.0

# argv: label, timeout seconds, [value to submit automatically: tests only, never passed by the server]
_WINDOW = r'''
import json, sys
label, timeout = sys.argv[1], float(sys.argv[2])
auto = sys.argv[3] if len(sys.argv) > 3 else ""
try:
    import tkinter as tk
    root = tk.Tk()
except Exception as e:
    print(json.dumps({"error": "%s: %s" % (type(e).__name__, e)}))
    sys.exit(0)
result = {"cancelled": True}
root.title("Bambu MCP - printer access code")
root.resizable(False, False)
frame = tk.Frame(root, padx=20, pady=16)
frame.pack()
tk.Label(frame, justify="left", text=(
    "Access code for %s\n\n"
    "Find it on the printer's screen: Settings > Network (or WLAN) > Access Code.\n"
    "It is saved in the Bambu MCP's encrypted store on this computer\n"
    "and is not sent to the chat."
) % label).pack(anchor="w")
value = tk.StringVar()
entry = tk.Entry(frame, textvariable=value, width=20, font=("Consolas", 16))
entry.pack(anchor="w", pady=(12, 4))
problem = tk.Label(frame, fg="#b00020", text="")
problem.pack(anchor="w")

def save(*_):
    code = "".join(value.get().split())
    if not (6 <= len(code) <= 12 and code.isalnum()):
        problem.config(text="An access code is 8 letters or digits.")
        return
    result.clear()
    result["code"] = code
    root.destroy()

def cancel(*_):
    root.destroy()

def expire():
    result.clear()
    result["timeout"] = True
    root.destroy()

buttons = tk.Frame(frame)
buttons.pack(anchor="e", pady=(10, 0))
tk.Button(buttons, text="Cancel", width=10, command=cancel).pack(side="right", padx=(8, 0))
tk.Button(buttons, text="Save", width=10, command=save, default="active").pack(side="right")
root.bind("<Return>", save)
root.bind("<Escape>", cancel)
root.protocol("WM_DELETE_WINDOW", cancel)
root.update_idletasks()
root.geometry("+%d+%d" % (
    max(0, (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2),
    max(0, (root.winfo_screenheight() - root.winfo_reqheight()) // 3),
))
root.attributes("-topmost", True)
root.lift()
entry.focus_force()
root.after(int(timeout * 1000), expire)
if auto:
    root.after(200, lambda: (value.set(auto), save()))
root.mainloop()
print(json.dumps(result))
'''


def ask_access_code(label: str, timeout: float = DEFAULT_TIMEOUT, _auto: str = "") -> tuple[str | None, str]:
    """Open the window and wait for it to close.

    Returns ``(code, "")`` when a code was entered, otherwise ``(None, reason)`` with a
    reason fit to show the user. Blocks for up to ``timeout`` seconds: call it from a worker
    thread, never from a request that must answer quickly.
    """
    # -I: isolated, so nothing in the working directory can shadow tkinter or json.
    args = [sys.executable, "-I", "-c", _WINDOW, label, str(float(timeout))]
    if _auto:
        args.append(_auto)
    try:
        done = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout + 20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # no console flash on Windows
        )
    except subprocess.TimeoutExpired:
        log.warning("ask_access_code: nobody answered the window within %d seconds", int(timeout))
        return None, f"nobody answered the window within {int(timeout)} seconds"
    except OSError as e:
        log.error("ask_access_code: cannot start the window: %s", e)
        return None, f"the window could not be opened ({e})"
    lines = done.stdout.strip().splitlines()
    try:
        reply = json.loads(lines[-1]) if lines else {}
    except ValueError as e:  # the message names a position, never the text
        log.debug("ask_access_code: the window's last line is not JSON: %s", e)
        reply = {}
    if not isinstance(reply, dict) or not reply:
        log.error("ask_access_code: window exited %s without an answer: %s", done.returncode, done.stderr[-300:])
        return None, "the window closed without an answer"
    if reply.get("code"):
        return str(reply["code"]), ""
    if reply.get("timeout"):
        return None, f"nobody answered the window within {int(timeout)} seconds"
    if reply.get("error"):
        return None, f"the window could not be opened ({reply['error']})"
    return None, "the window was cancelled"
