"""Stop hook: do not let Claude hand the user a look at the printer that a tool can take.

Reads the hook JSON on stdin. It speaks up only in a session that used this plugin's printer tools, only when the closing
message tells the user to look at the plate, or calls a part of it hidden without naming the bed move that shows it, and
only once per turn. It stores nothing, writes no file, contacts no host, and any fault of its own lets the turn end.
"""

import json
import os
import re
import sys

TAIL_BYTES = 2000000
USED = re.compile(r'"name":\s*"mcp__[^"]*bambu[^"]*__')

_THING = r"(?:the|your) (?:build |print |printer's )?(?:plate|bed)\b"
ASKS = re.compile(r"(?:^|\b(?:please|then|and|so|you can|could you|can you|you should|you need to|you may want to|have you|"
                  r"just) )(?:take a (?:quick )?look at|look at|check|inspect|glance at|eyeball|make sure) (?:that )?" + _THING, re.I)
BLIND = re.compile(r"\b(?:can't|cannot|can not|couldn't|could not|unable to) (?:see|show|tell|check|make out)\b|"
                   r"\b(?:is|are|stays?|was) (?:hidden|out of view|not visible)\b", re.I)
PLATE = re.compile(r"\b(?:plate|bed|corner)\b", re.I)
WAY = re.compile(r"\bbed_z\b|\bZ ?\d|\b(?:move|raise|lower|bring)\w* (?:up |down )?(?:the |your )?(?:bed|plate)\b|\bbed (?:move|up|down)\b", re.I)

ASKED = ("Your closing asks the user to look at the plate. You have the camera: call check_plate, look at the picture yourself, "
         "or have a helper that can see images do it, and say what it shows.")
HIDDEN = ("Your closing calls part of the plate hidden and stops there. check_plate names what the camera cannot see and the bed "
          "height that shows it. Ask the user for that one bed move in a line, or say in their words why it cannot be done.")


def problem(message):
    """Return the text to send back, or "" when the closing is fine."""
    text = re.sub(r"[*_`>#]", "", message.replace("\u2019", "'"))
    sentences = [s.strip() for s in re.split(r"(?<=[.!?:])\s+|\n+", text) if s.strip()]
    if any(ASKS.search(s) for s in sentences):
        return ASKED
    if any(BLIND.search(s) and PLATE.search(s) for s in sentences) and not WAY.search(text):
        return HIDDEN
    return ""


def used_printer_tools(path):
    """True when the end of the session's transcript holds a call to one of this plugin's tools."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - TAIL_BYTES))
        return bool(USED.search(fh.read().decode("utf-8", "replace")))


def main(stdin=None, stdout=None):
    try:
        event = json.loads((sys.stdin if stdin is None else stdin).read())
        message = event.get("last_assistant_message")
        if event.get("stop_hook_active") or not isinstance(message, str):
            return 0
        reason = problem(message)
        if reason and used_printer_tools(event["transcript_path"]):
            (sys.stdout if stdout is None else stdout).write(json.dumps({"decision": "block", "reason": reason}))
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        sys.exit(0)
