"""BAMBU_MCP_SERVE_SKILLS: a plugin that delivers the skills turns the server's own serving off.

The switch changes three things: which skill resources the server lists, the last sentence of the
server instructions, and nothing else. The get_skill tool stays registered and works either way.

Nothing here touches a printer. The child processes import server and list its resources through
the SDK's in-process Client; they write their log into a temp folder.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_switch.py
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ["BAMBU_MCP_LOG_FILE"] = str(Path(tempfile.mkdtemp(prefix="skill-switch-"), "test.log"))

import server  # noqa: E402
from tools.skills import get_skill  # noqa: E402

_VAR = "BAMBU_MCP_SERVE_SKILLS"
_LAST_ON = "If a skill does not load, call get_skill(name), or read skill://<name>/SKILL.md as a resource."
_LAST_OFF = ("The plugin that started this server brings these skills, so load them by name. "
             "If one does not load, call get_skill(name).")


def _skill_names() -> list[str]:
    return sorted(p.name for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file())


def test_the_switch_reads_the_table():
    assert server._serve_skills({}) is True
    assert server._serve_skills({_VAR: ""}) is True
    assert server._serve_skills({_VAR: "1"}) is True
    assert server._serve_skills({_VAR: "yes"}) is True
    assert server._serve_skills({_VAR: " 0 "}) is False
    assert server._serve_skills({_VAR: "0"}) is False


def test_the_instructions_differ_only_in_the_last_sentence_and_name_all_nine_skills():
    names = _skill_names()
    assert len(names) >= 9, names   # a later skill adds a name; every one must still be in the text
    on, off = server._instructions(True), server._instructions(False)
    assert on.endswith(_LAST_ON), on[-200:]
    assert "skill://" in on
    assert off.endswith(_LAST_OFF), off[-200:]
    assert "skill://" not in off
    for text in (on, off):
        assert all(name in text for name in names), [n for n in names if n not in text]
        assert len(text) <= 2048, len(text)


def _child(env_value: str | None) -> dict:
    """Start server in a fresh process and record every argument server.py gives sdk.make_server.

    The child wraps make_server to record all positional and keyword arguments, then imports server.
    Each argument is printed as JSON, so the parent can assert on the text the running server was
    given. Tools are listed the way test_sdk_port.py does for the installed major; skill resources only
    on major 2, where the SDK can serve them.
    """
    code = (
        "import asyncio, json, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "import sdk\n"
        "seen = {}\n"
        "_real_make_server = sdk.make_server\n"
        "def _spy_make_server(*args, **kwargs):\n"
        "    seen['args'], seen['kwargs'] = list(args), dict(kwargs)\n"
        "    return _real_make_server(*args, **kwargs)\n"
        "sdk.make_server = _spy_make_server\n"
        "import server\n"
        "kwargs = seen['kwargs']\n"
        "skills = kwargs.get('skills')\n"
        "recorded = {'args': seen['args'], 'version': kwargs.get('version'),\n"
        "            'skills': None if skills is None else str(skills),\n"
        "            'instructions': kwargs.get('instructions')}\n"
        "print('recorded=' + json.dumps(recorded))\n"
        "if sdk.MCP_MAJOR == 1:\n"
        "    listed = asyncio.run(server.mcp.list_tools())\n"
        "else:\n"
        "    from mcp.client import Client\n"
        "    async def listing():\n"
        "        async with Client(server.mcp) as c:\n"
        "            return await c.list_tools(), await c.list_resources()\n"
        "    tools, resources = asyncio.run(listing())\n"
        "    listed = getattr(tools, 'tools', tools)\n"
        "    res = getattr(resources, 'resources', resources)\n"
        "    print('skill_resources=' + str(sum(1 for r in res if str(r.uri).startswith('skill://'))))\n"
        "print('get_skill=' + str(any(t.name == 'get_skill' for t in listed)))\n"
        "if sdk.MCP_MAJOR == 1:\n"
        "    print('skipped: SDK 1.x serves no skill resources')\n"
    )
    env = dict(os.environ)
    env.pop(_VAR, None)
    if env_value is not None:
        env[_VAR] = env_value
    env["BAMBU_MCP_LOG_FILE"] = str(Path(tempfile.mkdtemp(prefix="skill-switch-child-"), "child.log"))
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-800:]
    got = {}
    for line in done.stdout.splitlines():
        if line.startswith("recorded="):
            got["recorded"] = json.loads(line[len("recorded="):])
        elif line.startswith("skipped"):
            got["skipped"] = line
            print(line)
        elif "=" in line:
            key, value = line.split("=", 1)
            got[key] = value
    return got


def _assert_seam_and_tools(got: dict, switch_off: bool):
    import sdk
    rec = got["recorded"]
    assert rec["args"] == ["bambu-mcp"], rec["args"]
    assert rec["version"] == server.__version__, rec["version"]
    if switch_off:
        assert rec["skills"] is None, rec
    else:
        assert rec["skills"] == str(sdk.SKILLS_DIR) and rec["skills"].endswith("skills"), rec
    # The text the running server was given: the switch decides which last sentence it carries.
    assert rec["instructions"] == server._instructions(not switch_off), rec["instructions"][-300:]
    assert ("skill://" in rec["instructions"]) == (not switch_off), rec["instructions"][-300:]
    assert (_LAST_OFF in rec["instructions"]) == switch_off, rec["instructions"][-300:]
    assert got["get_skill"] == "True", got
    if sdk.MCP_MAJOR == 1:
        assert "skipped" in got, got
    else:
        assert "skill_resources" in got, got
        if switch_off:
            assert got["skill_resources"] == "0", got
        else:
            assert int(got["skill_resources"]) > 0, got


def test_a_child_with_the_switch_off_is_given_no_skills_and_keeps_get_skill():
    _assert_seam_and_tools(_child("0"), switch_off=True)


def test_a_child_with_the_switch_unset_is_given_the_skills_folder_and_keeps_get_skill():
    _assert_seam_and_tools(_child(None), switch_off=False)


def test_get_skill_reads_a_skill_with_the_switch_off():
    saved = os.environ.get(_VAR)
    os.environ[_VAR] = "0"
    try:
        got = get_skill("printing")
    finally:
        if saved is None:
            os.environ.pop(_VAR, None)
        else:
            os.environ[_VAR] = saved
    assert "error" not in got, got
    assert got["name"] == "printing" and len(got["text"]) > 0, got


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
