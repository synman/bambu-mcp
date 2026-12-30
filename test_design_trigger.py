"""Tests for the cad-design UserPromptSubmit trigger: hooks/design_trigger.py and hooks/hooks.json.

The hook adds one line of context when a prompt asks for a part to be designed. It never blocks.

Run directly (no pytest needed):  .venv/bin/python3 test_design_trigger.py
"""

import ast
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOOK = ROOT / "hooks" / "design_trigger.py"
HOOKS_JSON = ROOT / "hooks" / "hooks.json"

LINE_A = ("The user is asking for a 3D part to be designed. Load the cad-design skill of the "
          "bambu-mcp plugin before you answer, and follow it.")
LINE_B = ("The user named 3D Builds. That is Claude's own feature and it runs in Claude's apps, "
          "not here. Say so in one line, offer this plugin's cad-design skill as the other way, "
          "and let the user pick.")
FILLER = "x " * 10000  # exactly 20,000 characters

POSITIVES = [
    ("use 3D  Builds\nto design a hook", "builds"),
    ("Design  A\nPART please", "design"),
    ("DESIGN  ME\na bracket", "design"),
    ("Model\nthis bracket", "design"),
    ("Make Me  A\nclip  to\nprint", "design"),
    ("3D  print a bracket", "design"),
    ("3d print an arm", "design"),
]
NEGATIVES = [
    "remodel this kitchen",
    "make me aware of the print queue",
    "what is the bed temperature",
    "make me a sandwich",
    "the design is a partial success",
]
# Each phrase edge, both sides: a phrase must not match inside a longer word or run past its end.
EDGE_NEGATIVES = [
    "redesign a part",             # leading edge of "design a part"
    "design a partition wall",     # trailing edge of "design a part"
    "redesign me a bracket",       # leading edge of "design me a"
    "design me aware of it",       # trailing edge of "design me a"
    "model thistle",               # trailing edge of "model this"
    "remake me a clip to print",   # leading edge of "make me a"
    "make me aware of what to print",  # trailing edge of "make me a"
    "make me a clip into print",   # leading edge of "to print"
    "make me a clip to printer",   # trailing edge of "to print"
    "13d builds",                  # leading edge of "3d builds"
    "3d buildsman",                # trailing edge of "3d builds"
    "x3d print a bracket",         # leading edge of "3d print a"
    "3d print and arm",            # trailing edge of "3d print a"
]

_module = None


def _hook():
    global _module
    if _module is None:
        spec = importlib.util.spec_from_file_location("design_trigger", HOOK)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _module = mod
    return _module


def _run(stdin_text):
    return subprocess.run([sys.executable, "hooks/design_trigger.py"], cwd=ROOT,
                          input=stdin_text, capture_output=True, text=True, timeout=30)


def _event(prompt):
    return json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": prompt})


# --- the phrase table --------------------------------------------------------


def test_phrase_table_positives():
    for prompt, kind in POSITIVES:
        got = _hook().match_phrase(prompt)
        assert got == kind, (prompt, got)


def test_phrase_table_negatives():
    for prompt in NEGATIVES:
        got = _hook().match_phrase(prompt)
        assert got == "", (prompt, got)


def test_word_edges_hold_on_both_sides():
    for prompt in EDGE_NEGATIVES:
        got = _hook().match_phrase(prompt)
        assert got == "", (prompt, got)


def test_builds_beats_design():
    assert _hook().match_phrase("use 3D Builds to design a part") == "builds"


def test_only_the_first_20000_characters_are_searched():
    before = "design a part " + FILLER
    after = FILLER + " design a part"
    assert _hook().match_phrase(before) == "design", before[:40]
    assert _hook().match_phrase(after) == "", after[-40:]


# --- main, called in process so its own guard is what is tested ---------------


class _ClosedStdout(io.StringIO):
    def write(self, text):
        raise ValueError("I/O operation on closed file")


def _main_in_process(stdin_text):
    out = io.StringIO()
    rc = _hook().main(stdin=io.StringIO(stdin_text), stdout=out)
    return rc, out.getvalue()


def test_main_returns_zero_and_writes_nothing_on_bad_input():
    bad_inputs = ["not json", "[1, 2]", json.dumps({"nope": 1}), json.dumps({"prompt": 5}), ""]
    for bad in bad_inputs:
        rc, out = _main_in_process(bad)
        assert rc == 0 and out == "", (bad, rc, out)


def test_main_adds_nothing_for_a_non_string_prompt_that_holds_a_phrase():
    for prompt in (["design a part"], {"x": "3d builds"}):
        rc, out = _main_in_process(json.dumps({"prompt": prompt}))
        assert rc == 0 and out == "", (prompt, rc, out)


def test_main_returns_zero_when_stdout_is_closed():
    rc = _hook().main(stdin=io.StringIO(_event("design a part")), stdout=_ClosedStdout())
    assert rc == 0


# --- the context text --------------------------------------------------------


def test_context_for_design_is_line_a_only():
    assert _hook().context_for("design") == LINE_A


def test_context_for_builds_is_line_a_newline_line_b():
    assert _hook().context_for("builds") == LINE_A + "\n" + LINE_B


def test_context_for_nothing_is_empty():
    assert _hook().context_for("") == ""


# --- the script as Claude Code runs it ---------------------------------------


def test_child_matching_prompt_adds_line_a():
    r = _run(_event("design a part for a bracket"))
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    out = json.loads(r.stdout)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "UserPromptSubmit"
    assert hso["additionalContext"] == LINE_A


def test_child_builds_prompt_adds_both_lines():
    r = _run(_event("use 3D Builds to design a hook"))
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["additionalContext"] == LINE_A + "\n" + LINE_B


def test_child_non_matching_prompt_is_silent():
    r = _run(_event("what is the bed temperature"))
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    assert r.stderr == ""


def test_child_bad_input_is_silent_and_exits_zero():
    bad_inputs = ["not json", json.dumps({"nope": 1}), json.dumps({"prompt": 5}), ""]
    for bad in bad_inputs:
        r = _run(bad)
        assert r.returncode == 0, (bad, r.returncode, r.stderr)
        assert r.stdout == "", (bad, r.stdout)
        assert r.stderr == "", (bad, r.stderr)


# --- hooks/hooks.json --------------------------------------------------------


def test_hooks_json_wires_one_python_command_hook():
    data = json.loads(HOOKS_JSON.read_text())
    assert list(data["hooks"]) == ["UserPromptSubmit", "Stop"]
    groups = data["hooks"]["UserPromptSubmit"]
    assert len(groups) == 1 and "matcher" not in groups[0], groups
    hooks = groups[0]["hooks"]
    assert len(hooks) == 1, hooks
    hook = hooks[0]
    assert hook["type"] == "command"
    assert hook["command"] == "python3"
    assert hook["args"] == ["${CLAUDE_PLUGIN_ROOT}/hooks/design_trigger.py"]
    assert hook["timeout"] == 5


# --- standard library only ----------------------------------------------------


def test_hook_imports_only_the_standard_library():
    names = set()
    for node in ast.walk(ast.parse(HOOK.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import in the hook"
            names.add(node.module.split(".")[0])
    stray = sorted(n for n in names if n not in sys.stdlib_module_names)
    assert not stray, stray


if __name__ == "__main__":
    import traceback

    failed = 0
    for tname, fn in sorted(globals().items()):
        if tname.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {tname}")
            except Exception:
                failed += 1
                print(f"FAIL {tname}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
