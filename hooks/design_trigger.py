"""UserPromptSubmit hook: point Claude at the cad-design skill when a prompt asks for a part to be designed.

Reads the hook JSON on stdin. On a match it prints one JSON object carrying additionalContext.
It never blocks a prompt, never writes to stderr and always exits 0.
"""

import json
import re
import sys

SCAN_LIMIT = 20000
LINE_A = ("The user is asking for a 3D part to be designed. Load the cad-design skill of the "
          "bambu-mcp plugin before you answer, and follow it.")
LINE_B = ("The user named 3D Builds. That is Claude's own feature and it runs in Claude's apps, "
          "not here. Say so in one line, offer this plugin's cad-design skill as the other way, "
          "and let the user pick.")

_BUILDS = re.compile(r"\b3d builds\b")
_DESIGN = (
    re.compile(r"\bdesign a part\b"),
    re.compile(r"\bdesign me a\b"),
    re.compile(r"\bmodel this\b"),
    re.compile(r"\bmake me a\b.*\bto print\b"),
    re.compile(r"\b3d print an?\b"),
)


def match_phrase(prompt):
    """Return "builds", "design" or "" for the prompt. Case-insensitive; whitespace runs count as one space."""
    text = " ".join(prompt[:SCAN_LIMIT].lower().split())
    if _BUILDS.search(text):
        return "builds"
    if any(pattern.search(text) for pattern in _DESIGN):
        return "design"
    return ""


def context_for(kind):
    """Return the context text for a match kind, or "" when there is nothing to add."""
    if kind == "design":
        return LINE_A
    if kind == "builds":
        return LINE_A + "\n" + LINE_B
    return ""


def main(stdin=None, stdout=None):
    try:
        source = sys.stdin if stdin is None else stdin
        out = sys.stdout if stdout is None else stdout
        prompt = json.loads(source.read()).get("prompt")
        if not isinstance(prompt, str):
            return 0
        context = context_for(match_phrase(prompt))
        if context:
            out.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit", "additionalContext": context}}))
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BaseException:
        sys.exit(0)
