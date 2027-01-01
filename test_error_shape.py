"""Every tool fails in one shape, {"error": "<reason>"}, and the skills are served and readable.

Nothing here touches a printer: no session is started, so every printer name is unknown.

Run directly (no pytest needed):  .venv/bin/python3 test_error_shape.py
"""

import asyncio
import functools
import inspect
import json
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
        sdk.add_tool(srv, fn, read_only=True)
        is_error, texts, _ = _through_client(srv, fn.__name__, {"name": "p"})
        assert not is_error, texts
        assert '"error": "gone"' in texts[0] or '"error":"gone"' in texts[0], texts


def test_get_skill_lists_and_reads_every_file_and_nothing_else():
    listed = get_skill()["skills"]
    folders = {p.parent.name for p in sdk.SKILLS_DIR.glob("*/SKILL.md")}
    assert set(listed) == folders and len(folders) == 11, listed.keys()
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


def test_every_skill_header_is_plain_text_a_newer_sdk_can_load():
    """The newer SDK reads the header as YAML at start and refuses to serve a bad one. The older one never looks."""
    heads = {p.parent.name: p.read_text(encoding="utf-8").split("---")[1].strip().splitlines()
             for p in sdk.SKILLS_DIR.glob("*/SKILL.md")}
    assert heads
    for name, head in heads.items():
        for line in (line for line in head if line[0] != " "):  # an indented line belongs to a ">-" block: any text will do
            value = line.split(": ", 1)[1]
            assert value == ">-" or ": " not in value and " #" not in value and value[-1] != ":" and value[0].isalnum(), (name, line[:60])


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


def _through_client(server_obj, tool: str, args: dict):
    """One call through a real MCP client: (is_error, text blocks, structured half)."""
    if sdk.MCP_MAJOR == 1:
        from mcp.shared.memory import create_connected_server_and_client_session as connect
        target = server_obj._mcp_server
    else:
        from mcp.client import Client as connect
        target = server_obj

    async def go():
        async with connect(target) as client:
            result = await client.call_tool(tool, args)
            return (sdk._either(result, "is_error", "isError"), [b.text for b in result.content],
                    sdk._either(result, "structured_content", "structuredContent"))
    return asyncio.run(go())


def _listed(srv):
    if sdk.MCP_MAJOR == 1:
        return asyncio.run(srv.list_tools())
    from mcp.client import Client

    async def go():
        async with Client(srv) as client:
            return (await client.list_tools()).tools
    return asyncio.run(go())


def test_every_registered_tool_fails_in_one_shape_on_the_wire():
    srv = sdk.make_server("t")
    fns = _registry.registered_tools()
    for fn in fns:
        @functools.wraps(fn)
        def stand_in(*args, **kwargs):
            raise ValueError("why")
        sdk.add_tool(srv, stand_in, read_only=_registry.ANNOTATIONS[fn.__name__][1])
    structured = 0
    for fn in fns:
        is_error, texts, data = _through_client(srv, fn.__name__, _kwargs(fn))
        assert not is_error and len(texts) == 1 and json.loads(texts[0]) == {"error": "why"}, (fn.__name__, texts)
        assert data is None or data == {"error": "why"}, (fn.__name__, data)
        structured += data is not None
    assert len(fns) == len(_registry.ANNOTATIONS) and structured >= 40, (len(fns), structured)


def test_every_real_tool_reports_an_unknown_printer_on_the_wire():
    seen = 0
    for fn in _registry.registered_tools():
        if fn.__name__ in NOT_CALLED:
            continue
        _, texts, data = _through_client(server.mcp, fn.__name__, _kwargs(fn))
        try:
            parsed = json.loads(texts[0])
        except (IndexError, ValueError):
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
            seen += 1
            assert data is None or data == parsed, (fn.__name__, data)
    assert seen >= 85, f"only {seen} tools were seen to fail on the wire"


def t_str(name: str) -> str:
    return "hello"


def t_rows(name: str) -> list[dict]:
    return [{"a": 1}, {"a": 2}]


def t_empty(name: str) -> list[dict]:
    return []


def t_union_dict(name: str) -> dict | list:
    return {"a": 1}


def t_union_list(name: str) -> dict | list:
    return [1, 2]


def t_dict(name: str) -> dict:
    return {"a": 1}


def test_a_success_reply_is_what_the_sdk_builds_by_itself():
    ours, theirs = sdk.make_server("ours"), sdk.make_server("theirs")
    tools = (t_str, t_rows, t_empty, t_union_dict, t_union_list, t_dict)
    for fn in tools:
        sdk.add_tool(ours, fn, read_only=True)
        theirs.add_tool(fn)
    for fn in tools:
        args = {"name": "p"}
        assert _through_client(ours, fn.__name__, args) == _through_client(theirs, fn.__name__, args), fn.__name__


def test_a_failure_keeps_its_other_keys_on_the_wire():
    def get_or_fail(name: str) -> str | dict:
        return {"error": "Error: gone", "detail": 1}

    srv = sdk.make_server("t")
    sdk.add_tool(srv, get_or_fail, read_only=True)
    _, texts, data = _through_client(srv, "get_or_fail", {"name": "p"})
    want = {"error": "gone", "detail": 1}
    assert json.loads(texts[0]) == want and data == want, (texts, data)


def test_the_output_schema_names_the_error():
    srv = sdk.make_server("t")
    _registry.register_tools(srv)
    named = 0
    for tool in _listed(srv):
        schema = sdk._either(tool, "output_schema", "outputSchema")
        if not schema:  # a tool that returns a plain dict: the SDK sends it as text only
            continue
        named += 1
        props = schema["properties"]
        assert "result" in props and "error" in props and props["error"]["type"] == "string", tool.name
        assert not {"result", "error"} & set(schema.get("required", [])), tool.name
    assert named >= 40, named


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
