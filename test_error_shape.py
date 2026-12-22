"""Every tool fails in one shape, {"error": "<reason>"}, and the skills are served and readable.

Nothing here touches a printer: no session is started, so every printer name is unknown.

Run directly (no pytest needed):  .venv/bin/python3 test_error_shape.py
"""

import asyncio
import inspect
import re
import sys
import types
import typing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import sdk  # noqa: E402
import server  # noqa: E402
from tools import _registry  # noqa: E402
from tools.skills import get_skill  # noqa: E402

# These act without a printer name (a network scan, a stored printer, a saved preference), or have no failure to give.
NOT_CALLED = {"add_printer", "discover_printers", "start_printer", "set_user_pref", "delete_user_pref", "remove_printer"}
WORKS_WITHOUT_A_PRINTER = {"dump_log", "get_configured_printers", "get_filament_catalog",
                           "get_printer_connection_status", "get_server_info", "get_skill", "get_user_pref", "get_user_prefs", "stop_stream"}


def _kwargs(fn):
    """Every required parameter filled with a value of its own type, and no permission given."""
    out = {}
    for name, p in inspect.signature(fn, eval_str=True).parameters.items():
        if p.default is not inspect.Parameter.empty:
            continue
        kind = typing.get_origin(p.annotation) or p.annotation
        out[name] = {int: 1, float: 1.0, bool: False, dict: {}, list: []}.get(kind, "nope")
    return out


def test_every_tool_reports_an_unknown_printer_the_same_way():
    wrong, seen = [], 0
    for fn in _registry.registered_tools():
        if fn.__name__ in NOT_CALLED:
            continue
        read_only = _registry.ANNOTATIONS[fn.__name__][1]
        result = sdk.published(fn, read_only=read_only)(**_kwargs(fn))
        if isinstance(result, dict) and "error" in result:
            seen += 1
            if not (isinstance(result["error"], str) and result["error"] and not result["error"].startswith("Error")):
                wrong.append((fn.__name__, result))
        elif fn.__name__ not in WORKS_WITHOUT_A_PRINTER:
            wrong.append((fn.__name__, str(result)[:120]))
    assert not wrong, wrong
    assert seen >= 85, f"only {seen} tools were seen to fail"


def test_every_old_failure_shape_leaves_as_one():
    def boom(kind):
        raise kind("why")

    for raw, want in (
        (lambda: "Error: no such thing", "no such thing"),
        (lambda: "Error refreshing it", "Error refreshing it"),
        (lambda: "Blocked: a print is running", "Blocked: a print is running"),
        (lambda: {"error": "Error: twice", "detail": 1}, "twice"),
        (lambda: boom(ValueError), "why"),
        (lambda: boom(sdk.ToolError), "why"),
        (lambda: (_ for _ in ()).throw(RuntimeError()), "RuntimeError"),
    ):
        def tool():
            """T."""
            return raw()
        got = sdk.published(tool, read_only=True)()
        assert got["error"] == want, (got, want)
    for fine in ("Errands are done", [], {"error": None}, {"error": {"code": 1}}, "ok", None):
        def tool():
            """T."""
            return fine
        assert sdk.published(tool, read_only=True)() == ("Errands are done" if fine == "Errands are done" else fine)


def test_an_error_passes_the_published_return_type_of_a_text_or_list_tool():
    def get_text(name: str) -> str:
        """T."""
        return "Error: gone"

    def get_list(name: str) -> list:
        """T."""
        raise ValueError("gone")

    srv = sdk.make_server("t")
    for fn in (get_text, get_list):
        srv.add_tool(sdk.published(fn, read_only=True))
        if sdk.MCP_MAJOR == 1:
            out = asyncio.run(srv.call_tool(fn.__name__, {"name": "p"}))
            text = (out[0] if isinstance(out, tuple) else out)[0].text
        else:
            from mcp.client import Client

            async def go(tool=fn.__name__):
                async with Client(srv) as client:
                    result = await client.call_tool(tool, {"name": "p"})
                    assert not result.is_error, result
                    return result.content[0].text
            text = asyncio.run(go())
        assert '"error": "gone"' in text or '"error":"gone"' in text, text


def test_get_skill_lists_and_reads_every_file_and_nothing_else():
    listed = get_skill()["skills"]
    folders = {p.parent.name for p in sdk.SKILLS_DIR.glob("*/SKILL.md")}
    assert set(listed) == folders and len(folders) == 7, listed.keys()
    for name, row in listed.items():
        assert len(row["description"]) > 80, name
        for file in row["files"]:
            assert get_skill(name, file)["text"] == (sdk.SKILLS_DIR / name / file).read_text(encoding="utf-8")
    assert "choose one of" in get_skill("nope")["error"]
    for bad in ("../../server.py", "/etc/hosts", "references", ""):
        assert "error" in get_skill("printing", bad), bad


def test_a_skill_names_itself_and_every_file_it_points_to_exists():
    for main in sdk.SKILLS_DIR.glob("*/SKILL.md"):
        text = main.read_text(encoding="utf-8")
        assert re.search(rf"^name: {re.escape(main.parent.name)}$", text, re.M), main
        assert len(text.splitlines()) < 500, main
        for path in main.parent.rglob("*.md"):
            for ref in re.findall(r"`(references/[\w.-]+\.md)`", path.read_text(encoding="utf-8")):
                assert (main.parent / ref).is_file(), (path, ref)
        for ref in main.parent.glob("references/*"):
            assert f"references/{ref.name}" in text, f"{main} never points to {ref.name}"


def test_every_tool_a_skill_names_in_a_table_or_call_exists():
    tools = {fn.__name__ for fn in _registry.registered_tools()}
    verbs = r"(?:get|set|judge|capture|start|stop|print|send|select|load|unload|analyze|open|view|refresh|delete)"
    for path in sdk.SKILLS_DIR.rglob("*.md"):
        for name in re.findall(rf"`({verbs}_[a-z_]+)\(", path.read_text(encoding="utf-8")):
            assert name in tools, (path.relative_to(ROOT), name)


def test_no_skill_teaches_an_older_error_shape():
    for path in sdk.SKILLS_DIR.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        for old in ("`Error: ", "`Blocked: ", "leading `Error`"):
            assert old not in text, (path.relative_to(ROOT), old)


def test_the_instructions_name_every_skill_and_fit():
    text = server.mcp.instructions
    assert len(text) <= 2048
    for folder in sdk.SKILLS_DIR.glob("*/SKILL.md"):
        assert folder.parent.name in text, folder.parent.name


def test_a_new_sdk_serves_every_skill_file():
    if sdk.MCP_MAJOR == 1:
        return
    from mcp.client import Client

    async def go():
        async with Client(server.mcp) as client:
            return {str(r.uri) for r in (await client.list_resources()).resources}
    served = asyncio.run(go())
    for path in sdk.SKILLS_DIR.rglob("*.md"):
        assert f"skill://{path.relative_to(sdk.SKILLS_DIR).as_posix()}" in served, path


if __name__ == "__main__":
    import traceback

    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and isinstance(fn, types.FunctionType):
            try:
                fn()
                print(f"ok   {name}")
            except Exception:
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
