"""What moving to mcp 2.x and to a network mount must not break. Runs on both SDK majors.

Nothing here touches a printer: the tools under test are stand-ins, and the servers listen on
127.0.0.1 only.

Run directly (no pytest needed):  .venv/bin/python3 test_sdk_port.py
"""

import asyncio
import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.pop("BAMBU_MCP_ADMIN_TOKEN_SHA256", None)

import admin_gate  # noqa: E402
import api_server  # noqa: E402
import daemon_port  # noqa: E402
import public_url  # noqa: E402
import sdk  # noqa: E402
import secrets_store  # noqa: E402
import server  # noqa: E402

TOKEN = "test-token-not-a-secret"
HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class _env:
    def __init__(self, **values):
        self.values = values

    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in self.values}
        for k, v in self.values.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _overlap(tools, printers):
    """Run the wrapped tools at once; return the most that were inside at the same time."""
    state = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def body(name):
        with guard:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.1)
        with guard:
            state["now"] -= 1
        return {"ok": True}

    threads = []
    for tool, printer in zip(tools, printers):
        fn = type(body)(body.__code__, body.__globals__, tool, None, body.__closure__)
        wrapped = sdk.published(fn, read_only=tool.startswith("get_"))
        threads.append(threading.Thread(target=wrapped, kwargs={"name": printer}))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return state["peak"]


def test_two_writes_to_one_printer_take_turns():
    assert _overlap(["set_bed_temp", "print_file", "send_gcode"], ["p1"] * 3) == 1


def test_writes_to_two_printers_do_not_wait_for_each_other():
    assert _overlap(["set_bed_temp", "set_bed_temp"], ["p1", "p2"]) == 2


def test_a_stop_never_waits_behind_another_write():
    for tool in ("stop_print", "pause_print"):
        assert _overlap(["upload_file", tool], ["p1", "p1"]) == 2, tool


def test_reads_do_not_wait():
    assert _overlap(["get_temperatures", "get_job_info"], ["p1", "p1"]) == 2


def _call(server_obj, tool, args):
    """(is_error, text) for one call through the real server object, on either SDK."""
    if sdk.MCP_MAJOR == 1:
        try:
            out = asyncio.run(server_obj.call_tool(tool, args))
        except sdk.ToolError as exc:
            return True, str(exc)
        blocks = out[0] if isinstance(out, tuple) else out
        return False, blocks[0].text
    from mcp.client import Client

    async def go():
        async with Client(server_obj) as client:
            result = await client.call_tool(tool, args)
            return bool(result.is_error), result.content[0].text
    return asyncio.run(go())


def test_the_model_reads_the_reason_for_a_crash():
    def set_thing(name: str) -> dict:
        """A tool that breaks."""
        raise ValueError("the reason, in words")

    srv = sdk.make_server("t")
    sdk.add_tool(srv, set_thing, read_only=False)
    is_error, text = _call(srv, "set_thing", {"name": "p1"})
    assert not is_error and json.loads(text) == {"error": "the reason, in words"}, text


def test_one_log_line_per_call_and_no_argument_or_error_text_in_it():
    lines = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append((record.levelname, record.getMessage()))
    sdk.calls.addHandler(handler)

    def get_ok(name): return {"a": 1}
    def get_dict_error(name): return {"error": "SECRET"}
    def get_text_error(name): return "Error: SECRET"
    def get_crash(name): raise KeyError("SECRET")
    try:
        for fn in (get_ok, get_dict_error, get_text_error, get_crash):
            sdk.published(fn, read_only=True)(name="SECRET")
    finally:
        sdk.calls.removeHandler(handler)
    assert [(lvl, " ".join(m.split()[:3])) for lvl, m in lines] == [
        ("INFO", "tool get_ok ok"), ("WARNING", "tool get_dict_error error"),
        ("WARNING", "tool get_text_error error"), ("ERROR", "tool get_crash failed")], lines
    assert not any("SECRET" in m for _, m in lines), lines


def _post(client, method, params=None, token=None, raw=None):
    headers = dict(HEADERS, **({"Authorization": f"Bearer {token}"} if token else {}))
    body = raw if raw is not None else json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    return client.post("/mcp", headers=headers, content=body)


def test_an_alert_reaches_a_client_listening_over_http():
    """Published from a printer thread, through the real gate and mount. Only 2.x can push."""
    uri = "bambu://alerts/P1"
    if sdk.MCP_MAJOR == 1:
        assert sdk.push_resource_updated(server.mcp, uri) is False
        return
    import socket

    import uvicorn
    from mcp.client import Client

    # A second app in this process needs its own server object.
    saved, server.mcp = server.mcp, sdk.make_server("t")
    assert sdk.push_resource_updated(server.mcp, uri) is False  # nobody has listened yet
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(server._http_app("127.0.0.1", port), host="127.0.0.1", port=port,
                                        log_level="error"))
    serving = threading.Thread(target=web.run, daemon=True)
    serving.start()

    async def listen():
        while not web.started:
            await asyncio.sleep(0.05)
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            async with client.listen(resource_subscriptions=[uri]) as events:
                def publish():
                    sdk.push_resource_updated(server.mcp, "bambu://alerts/other")
                    assert sdk.push_resource_updated(server.mcp, uri) is True
                threading.Thread(target=publish).start()
                return await asyncio.wait_for(anext(events), 10)

    try:
        assert str(asyncio.run(asyncio.wait_for(listen(), 30)).uri) == uri
    finally:
        web.should_exit = True
        serving.join(10)
        server.mcp = saved


def test_an_alert_is_wired_to_the_push():
    from notifications import notifications as live

    sent, real = [], sdk.push_resource_updated
    sdk.push_resource_updated = lambda srv, uri: sent.append((srv, uri))
    try:
        live._try_push("P1")
    finally:
        sdk.push_resource_updated = real
    assert sent == [(server.mcp, "bambu://alerts/P1")], sent


def test_a_printer_added_later_is_watched_and_each_update_runs_once():
    import types

    import auth
    import session_manager as sm
    from camera import job_monitor
    from data_collector import data_collector

    seen, printers = [], {}
    manager = sm.SessionManager()
    manager.start_all = lambda: None
    manager.get_printer = printers.get
    swaps = [(sm, "session_manager", manager), (auth, "get_configured_printer_names", lambda: ["A", "B"]),
             (api_server, "start", lambda **k: None),
             (data_collector, "on_update", lambda n, p: seen.append(("data", n))),
             (data_collector, "_collectors", {}),
             (job_monitor, "register", lambda n: seen.append(("register", n))),
             (job_monitor, "on_update", lambda n: seen.append(("monitor", n)))]
    saved = [(o, k, getattr(o, k)) for o, k, _ in swaps]
    try:
        for o, k, v in swaps:
            setattr(o, k, v)
        server._startup()
        assert set(data_collector._collectors) == {"A", "B"}
        printers.update(A=types.SimpleNamespace(), Late=types.SimpleNamespace())
        for name in ("A", "Late", "gone"):
            for callback in manager._update_callbacks:
                callback(name)
        assert seen == [(what, n) for n in ("A", "Late") for what in ("data", "register", "monitor")], seen
        assert set(data_collector._collectors) == {"A", "B", "Late"}
    finally:
        for o, k, v in saved:
            setattr(o, k, v)


def test_the_mount_refuses_every_tool_call_without_the_token():
    from starlette.testclient import TestClient

    call = {"name": "get_user_pref", "arguments": {"key": "x"}}
    rest = {"up"}  # emptied below to play a dead REST API
    answering, api_server.is_answering = api_server.is_answering, lambda: bool(rest)
    try:
        # One app per process: a 1.x session manager starts once.
        app = server._http_app("127.0.0.1", 8000)
    finally:
        api_server.is_answering = answering
    with _env(BAMBU_MCP_ADMIN_TOKEN_SHA256=HASH):
        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            for token in (None, "wrong"):
                refused = _post(client, "tools/call", call, token)
                assert refused.status_code == 403, refused.text
                assert "www-authenticate" not in refused.headers
            assert _post(client, "", raw="not json").status_code == 403
            assert _post(client, "", raw="[]").status_code == 403
            assert _post(client, "tools/list").status_code == 200
            assert _post(client, "tools/call", call, TOKEN).status_code == 200
            health = client.get("/healthz")
            assert health.status_code == 200 and health.json() == {
                "status": "ok", "rest": "ok", "version": server.__version__}
            assert client.get("/healthz", headers={"Host": "elsewhere"}).status_code == 200
            rest.clear()
            health = client.get("/healthz")
            assert health.status_code == 503 and health.json()["rest"] == "down", health.text
            assert _post(client, "tools/list").status_code == 200
            strange = client.post("/mcp", headers=dict(HEADERS, Host="evil.example"), content=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}))
            assert strange.status_code == 421, strange.status_code


def test_a_busy_rest_server_reads_as_up_and_a_stopped_one_as_down():
    import socket

    assert api_server.is_answering() is False
    port = api_server.start()
    try:
        assert api_server.is_answering() is True
        with socket.create_connection(("127.0.0.1", port)) as held:
            held.sendall(b"GET /api/server_info HT")  # one unfinished request holds the only worker
            time.sleep(0.2)
            assert api_server.is_answering() is True
    finally:
        api_server.stop()
    assert api_server.is_answering() is False


def test_a_port_taken_after_the_pool_check_moves_the_rest_server_to_the_next_one():
    import socket
    import urllib.request

    from port_pool import port_pool

    taken = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    taken.bind(("0.0.0.0", 0))
    taken.listen(1)
    lost = taken.getsockname()[1]
    real, announced = port_pool._is_available_locked, []
    # The pool's check passes for the lost port, as it did the moment before the other program took it.
    port_pool._is_available_locked = lambda port: port == lost or real(port)
    mdns, api_server._register_mdns = api_server._register_mdns, announced.append
    try:
        port = api_server.start(port=lost)
        try:
            assert port != lost, "start() gave back a port another program holds"
            assert announced == [port], announced
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/server_info", timeout=5) as resp:
                assert resp.status == 200
            assert lost not in port_pool.get_state()["pool_claimed"]
        finally:
            api_server.stop()
    finally:
        port_pool._is_available_locked, api_server._register_mdns = real, mdns
        taken.close()


def test_a_proxy_host_name_is_let_in_without_a_port():
    from starlette.testclient import TestClient

    # A second app in this process needs its own server object.
    saved, server.mcp = server.mcp, sdk.make_server("t")
    try:
        with _env(BAMBU_MCP_ALLOWED_HOSTS="bambu.example"):
            with TestClient(server._http_app("127.0.0.1", 8000), base_url="http://127.0.0.1:8000") as client:
                got = client.post("/mcp", headers=dict(HEADERS, Host="bambu.example"), content=json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}))
                assert got.status_code == 200, got.status_code
    finally:
        server.mcp = saved


def test_a_wider_listen_address_needs_a_token():
    with _env(BAMBU_MCP_ADMIN_TOKEN_SHA256=None):
        admin_gate.check_exposure("127.0.0.1")
        try:
            admin_gate.check_exposure("0.0.0.0")
        except RuntimeError:
            pass
        else:
            raise AssertionError("listened on every address with no token")
    with _env(BAMBU_MCP_ADMIN_TOKEN_SHA256="not-a-hash"):
        try:
            admin_gate.allowed(None)
        except RuntimeError:
            pass
        else:
            raise AssertionError("a malformed hash read as no gate")


def test_every_rest_write_needs_the_token_and_plain_reads_do_not():
    app = api_server._build_app()
    client = app.test_client()
    writes = 0
    with _env(BAMBU_MCP_ADMIN_TOKEN_SHA256=HASH):
        for rule in app.url_map.iter_rules():
            for method in rule.methods & {"POST", "PATCH", "PUT", "DELETE"}:
                writes += 1
                got = client.open(rule.rule, method=method)
                assert got.status_code == 403, (method, rule.rule, got.status_code)
        for path in admin_gate.REST_PRIVATE:
            assert client.get(path).status_code == 403, path
            assert client.get(path + "/").status_code in (403, 404), path
        assert client.get("/api/openapi.json").status_code == 200
        assert client.get("/api/dump_log", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert writes >= 50, writes
    with _env(BAMBU_MCP_ADMIN_TOKEN_SHA256=None):
        assert client.get("/api/dump_log").status_code == 200


def test_generated_serves_only_the_show_me_files():
    client = api_server._build_app().test_client()
    saved = public_url.GENERATED_DIR
    with tempfile.TemporaryDirectory() as tmp:
        public_url.GENERATED_DIR = Path(tmp)
        try:
            Path(tmp, "plate_viewer_p 1.html").write_text("page")
            Path(tmp, "other.html").write_text("no")
            Path(tmp, "plate_layout_link.png").symlink_to(Path(tmp, "other.html"))
            assert client.get("/api/generated?file=plate_viewer_p%201.html").data == b"page"
            for bad in ("other.html", "plate_layout_link.png", "plate_viewer_..%2Fother.html", "../other.html"):
                assert client.get(f"/api/generated?file={bad}").status_code == 404, bad
        finally:
            public_url.GENERATED_DIR = saved


def test_links_carry_the_public_host():
    from tools import url_factory

    with _env(BAMBU_MCP_PUBLIC_HOST="printers.example"):
        assert url_factory._api_base().startswith("http://printers.example:")
        assert api_server.get_url().startswith("http://printers.example:")
    with _env(BAMBU_MCP_PUBLIC_HOST=None):
        assert public_url.base(1) == "http://localhost:1"


def test_a_pid_file_naming_this_process_does_not_block_a_start():
    saved = daemon_port._PID_FILE, daemon_port._PORT_FILE
    with tempfile.TemporaryDirectory() as tmp:
        daemon_port._PID_FILE, daemon_port._PORT_FILE = Path(tmp, "pid"), Path(tmp, "port")
        try:
            daemon_port._PID_FILE.write_text(str(os.getpid()))
            daemon_port.ensure_singleton()
            assert not daemon_port._PID_FILE.exists()
            daemon_port._PID_FILE.write_text(str(os.getppid()))
            try:
                daemon_port.ensure_singleton()
            except RuntimeError:
                pass
            else:
                raise AssertionError("a second daemon was allowed")
        finally:
            daemon_port._PID_FILE, daemon_port._PORT_FILE = saved


def test_a_pid_file_naming_a_thread_of_this_process_does_not_block_a_start():
    saved = daemon_port._PID_FILE, daemon_port._PORT_FILE, daemon_port._OWN_TASKS
    with tempfile.TemporaryDirectory() as tmp:
        daemon_port._PID_FILE, daemon_port._PORT_FILE = Path(tmp, "pid"), Path(tmp, "port")
        daemon_port._OWN_TASKS = Path(tmp, "task")
        try:
            # The parent is alive and is not this process. Listed as a thread of ours, it must not block.
            Path(tmp, "task", str(os.getppid())).mkdir(parents=True)
            daemon_port._PID_FILE.write_text(str(os.getppid()))
            daemon_port.ensure_singleton()
            assert not daemon_port._PID_FILE.exists()
        finally:
            daemon_port._PID_FILE, daemon_port._PORT_FILE, daemon_port._OWN_TASKS = saved


def test_two_first_callers_at_once_get_one_master_key_and_no_error():
    import threading
    import time
    from unittest import mock

    real = os.urandom

    def slow(n):
        time.sleep(0.2)            # holds the first caller inside key creation
        return real(n)

    with tempfile.TemporaryDirectory() as tmp, _env(BAMBU_MCP_SECRETS_KEY=None, BAMBU_MCP_SECRETS_KEY_FILE=None):
        got, errors = [], []

        def call():
            try:
                got.append(secrets_store._get_key())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(secrets_store, "_KEY_PATH", Path(tmp, "master.key")), \
                mock.patch.object(secrets_store, "_STORE_PATH", Path(tmp, "secrets.enc")), \
                mock.patch.dict(sys.modules, {"keyring": None}), \
                mock.patch.object(secrets_store.os, "urandom", slow):
            threads = [threading.Thread(target=call) for _ in range(2)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        assert not errors, errors
        assert len(got) == 2 and got[0] == got[1], got


def test_the_master_key_can_come_from_a_file_and_a_missing_file_is_an_error():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "key")
        path.write_text("33" * 32 + "\n")
        with _env(BAMBU_MCP_SECRETS_KEY_FILE=str(path)):
            assert secrets_store._get_key() == bytes.fromhex("33" * 32)
        with _env(BAMBU_MCP_SECRETS_KEY_FILE=str(path) + "-gone"):
            try:
                secrets_store._get_key()
            except FileNotFoundError:
                pass
            else:
                raise AssertionError("a missing key file fell through to another key")


def test_a_port_with_a_just_closed_connection_is_still_ours_but_a_listener_is_not():
    import socket

    from port_pool import PortPool
    for host in ("0.0.0.0", "127.0.0.1"):
        with socket.socket() as server_side:
            server_side.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server_side.bind((host, 0))
            server_side.listen()
            port = server_side.getsockname()[1]
            assert not PortPool(port, port).is_available(port), f"a listener on {host} was missed"
            client = socket.create_connection(("127.0.0.1", port))
            accepted, _ = server_side.accept()
            accepted.close()  # The server closes first, so its side waits in TIME_WAIT.
            assert client.recv(1) == b""
            client.close()
        assert PortPool(port, port).allocate(preferred=port) == port


def test_two_printers_saved_at_once_are_both_kept_and_a_wrong_key_erases_nothing():
    import auth

    saved = secrets_store._STORE_PATH
    with tempfile.TemporaryDirectory() as tmp:
        secrets_store._STORE_PATH = Path(tmp, "secrets.enc")
        try:
            with _env(BAMBU_MCP_SECRETS_KEY="11" * 32):
                names = [f"p{i}" for i in range(6)]
                threads = [threading.Thread(target=auth.save_printer_credentials, args=(n, "10.0.0.1", "x", "s"))
                           for n in names]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                assert sorted(auth.get_configured_printer_names()) == names
                assert all(auth.get_printer_credentials(n) for n in names)
            before = secrets_store._STORE_PATH.read_bytes()
            with _env(BAMBU_MCP_SECRETS_KEY="22" * 32):
                try:
                    secrets_store.set("k", "v")
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("saved over entries it could not read")
            assert secrets_store._STORE_PATH.read_bytes() == before
        finally:
            secrets_store._STORE_PATH = saved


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
