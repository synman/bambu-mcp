"""Tests for the Claude Code plugin package: the two manifests, the server entry and plugin_launch.py.

plugin_launch.py starts server.py over stdio from a virtual environment the plugin builds for
itself. Its state table is tested row by row with a fake run and a fake execv, in temp folders,
so no real pip install or server start happens here.

Run directly (no pytest needed):  .venv/bin/python3 test_plugin_package.py
"""

import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

PLUGIN_DIR = ".claude-plugin"
LAUNCH_PY = ROOT / "plugin_launch.py"
OLD_PYTHON = (3, 9, 6, "final", 0)
NEW_PYTHON = (3, 12, 1, "final", 0)
AUTHOR = {"name": "Shell M. Shrader"}
LOCAL = {"BAMBU_MCP_MODE": "local"}
UNFILLED = "${user_config.mode}"
REMOTE_ADDRESS = "https://x.example/mcp"
NO_MODE_MSG = (
    "bambu-mcp: no Mode is set. Set the plugin's Mode to local to run the printer server on this "
    "computer, or set a Server address to use a server that already runs."
)


def _env(mode=None, address=None):
    pairs = (("BAMBU_MCP_MODE", mode), ("BAMBU_MCP_REMOTE_URL", address))
    return {key: value for key, value in pairs if value is not None}
EXPECTED_MCP = {
    "mcpServers": {
        "bambu-mcp": {
            "command": "python3",
            "args": ["${CLAUDE_PLUGIN_ROOT}/plugin_launch.py"],
            "env": {
                "BAMBU_MCP_SERVE_SKILLS": "0",
                "BAMBU_MCP_LOG_FILE": "${CLAUDE_PLUGIN_DATA}/bambu-mcp.log",
                "BAMBU_MCP_UPLOADS_DIR": "${CLAUDE_PLUGIN_DATA}/uploads",
                "BAMBU_MCP_REMOTE_URL": "${user_config.server_url}",
                "BAMBU_MCP_REMOTE_TOKEN": "${user_config.server_token}",
                "BAMBU_MCP_MODE": "${user_config.mode}",
            },
        }
    }
}


def _pl():
    return importlib.import_module("plugin_launch")


def _load(rel):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def _exits(fn):
    """Return the message of the SystemExit that fn raises; fail when it does not raise."""
    try:
        fn()
    except SystemExit as exc:
        return str(exc.code)
    raise AssertionError("expected SystemExit")


def _returns(fn):
    try:
        return fn()
    except SystemExit as exc:
        raise AssertionError(f"expected no stop, got SystemExit: {exc.code!r}") from None


def _as(version_info):
    return mock.patch.object(sys, "version_info", version_info)


class FakeRun:
    """Records each command and returns scripted return codes in call order.

    A successful venv creation leaves a python3 behind, as the real one does.
    """

    def __init__(self, codes=()):
        self.calls = []
        self.kwargs = []
        self.codes = list(codes)

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        self.kwargs.append(kwargs)
        code = self.codes.pop(0) if self.codes else 0
        if cmd[1:3] == ["-m", "venv"] and code == 0:
            py = Path(cmd[-1]) / "bin" / "python3"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("")
        return SimpleNamespace(returncode=code)

    def assert_all_stdout_to_stderr(self):
        assert self.kwargs, "no command was recorded"
        for kwargs in self.kwargs:
            assert kwargs.get("stdout") is sys.stderr, kwargs


def _real_dependencies():
    import tomllib

    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["dependencies"]


def _seed(data, version):
    """Make data/venv look installed at version."""
    py = data / "venv" / "bin" / "python3"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("")
    (data / "venv" / ".bambu-mcp-version").write_text(version)


# --- manifests and the server entry -------------------------------------------------


def test_plugin_manifest_is_valid_and_names_the_plugin():
    manifest = _load(f"{PLUGIN_DIR}/plugin.json")
    assert manifest["name"] == "bambu-mcp"
    assert "version" not in manifest
    assert manifest["author"] == AUTHOR
    assert manifest["homepage"] == manifest["repository"] == "https://github.com/synman/bambu-mcp"
    assert manifest["license"] == "MIT"
    assert 4 <= len(manifest["keywords"]) <= 6
    assert manifest["description"]


def test_marketplace_manifest_points_at_the_repo_root():
    market = _load(f"{PLUGIN_DIR}/marketplace.json")
    assert market["name"] == "bambu-mcp"
    assert "version" not in market
    assert market["owner"] == AUTHOR
    assert market["description"]
    assert len(market["plugins"]) == 1
    entry = market["plugins"][0]
    assert entry["name"] == "bambu-mcp"
    assert entry["source"] == "./"
    assert "version" not in entry
    assert entry["description"]


def test_the_server_entry_lives_in_the_plugin_manifest_and_is_exact():
    manifest = _load(f"{PLUGIN_DIR}/plugin.json")
    assert {"mcpServers": manifest["mcpServers"]} == EXPECTED_MCP


def test_the_repo_root_holds_no_project_mcp_file():
    """A root .mcp.json is also read as project config by anyone who opens a clone of the repo."""
    assert not (ROOT / ".mcp.json").exists()


def test_a_second_start_waits_for_the_first_install_and_then_installs_nothing():
    import fcntl
    import threading

    pl = _pl()
    run = FakeRun()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        data.mkdir()
        done = []
        with (data / pl.LOCK_NAME).open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            worker = threading.Thread(target=lambda: done.append(pl.ensure_venv(ROOT, data, "9.9.9", run=run)))
            worker.start()
            worker.join(0.5)
            assert worker.is_alive() and run.calls == [], run.calls
            _seed(data, "9.9.9")
            fcntl.flock(held, fcntl.LOCK_UN)
        worker.join(10)
        assert not worker.is_alive() and done == [data / "venv" / "bin" / "python3"], done
        assert run.calls == [], run.calls


def test_the_readme_says_what_moves_to_the_plugin_data_folder():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "The log and uploaded files move to the plugin's data folder." in readme


# --- plugin_launch.py: the state table ----------------------------------------


def test_find_python_on_39_takes_python312_when_found():
    found = _pl().find_python((3, 9, 6), lambda name: "/fake/" + name if name == "python3.12" else None)
    assert found == "/fake/python3.12"


def test_find_python_on_39_with_none_found_exits_naming_312():
    msg = _exits(lambda: _pl().find_python((3, 9, 6), lambda name: None))
    assert "3.12" in msg


def test_find_python_on_312_and_313_returns_none():
    assert _pl().find_python((3, 12, 1), lambda name: "/fake") is None
    assert _pl().find_python((3, 13, 0), lambda name: "/fake") is None


def test_find_python_prefers_313_over_312():
    found = _pl().find_python((3, 9, 6), lambda name: "/fake/" + name)
    assert found == "/fake/python3.13"


def test_read_version_equals_the_server_version():
    import server

    assert _pl().read_version(ROOT) == server.__version__


def test_data_dir_prefers_the_flag_then_the_env_then_exits():
    pl = _pl()
    assert pl.data_dir(["--data", "/a/b"], {"CLAUDE_PLUGIN_DATA": "/env"}) == Path("/a/b")
    assert pl.data_dir([], {"CLAUDE_PLUGIN_DATA": "/env"}) == Path("/env")
    assert "CLAUDE_PLUGIN_DATA" in _exits(lambda: pl.data_dir([], {}))
    assert pl.data_dir(["--setup", "--data"], {"CLAUDE_PLUGIN_DATA": "/env"}) == Path("/env")
    assert "CLAUDE_PLUGIN_DATA" in _exits(lambda: pl.data_dir(["--data"], {}))
    assert pl.data_dir(["--data", ""], {"CLAUDE_PLUGIN_DATA": "/env"}) == Path("/env")


def test_needs_install_only_when_the_venv_or_its_version_differs():
    pl = _pl()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        assert pl.needs_install(data, "1.0")
        _seed(data, "1.0")
        assert not pl.needs_install(data, "1.0")
        assert pl.needs_install(data, "1.1")
        (data / "venv" / "bin" / "python3").unlink()
        assert pl.needs_install(data, "1.0")


def test_fresh_install_builds_the_venv_and_writes_the_version_after_success():
    pl = _pl()
    run = FakeRun()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        py = pl.ensure_venv(ROOT, data, "1.17.0", run=run)
        assert py == data / "venv" / "bin" / "python3"
        assert run.calls[0] == [sys.executable, "-m", "venv", str(data / "venv")]
        assert (data / "venv" / ".bambu-mcp-version").read_text(encoding="utf-8") == "1.17.0"
        assert not pl.needs_install(data, "1.17.0")
    assert len(run.calls) == 2
    run.assert_all_stdout_to_stderr()


def test_pip_installs_exactly_the_pyproject_dependencies_and_never_the_root():
    pl = _pl()
    run = FakeRun()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        py = pl.ensure_venv(ROOT, data, "1.17.0", run=run)
    deps = _real_dependencies()
    assert deps, "pyproject.toml must list dependencies"
    assert pl.read_dependencies(ROOT) == deps
    assert run.calls[1] == [
        str(py), "-m", "pip", "install", "--disable-pip-version-check", *deps,
    ]
    for cmd in run.calls:
        assert str(ROOT) not in cmd, cmd
    assert not any(arg.startswith(str(ROOT)) for arg in run.calls[1]), run.calls[1]


def test_pyproject_without_dependencies_exits_and_writes_no_version_file():
    pl = _pl()
    run = FakeRun()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "root"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            '[project]\nname = "x"\nversion = "1.0"\n', encoding="utf-8"
        )
        data = Path(tmp) / "data"
        msg = _exits(lambda: pl.ensure_venv(root, data, "1.0", run=run))
        assert "dependencies" in msg
        assert run.calls == []
        assert not (data / "venv" / ".bambu-mcp-version").exists()


def test_failing_pip_exits_and_writes_no_version_file():
    pl = _pl()
    run = FakeRun(codes=[0, 1])
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        msg = _exits(lambda: pl.ensure_venv(ROOT, data, "1.17.0", run=run))
        assert "pip" in msg
        assert not (data / "venv" / ".bambu-mcp-version").exists()
        assert pl.needs_install(data, "1.17.0")
    run.assert_all_stdout_to_stderr()


def test_failing_venv_creation_exits_and_writes_no_version_file():
    pl = _pl()
    run = FakeRun(codes=[1])
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        _exits(lambda: pl.ensure_venv(ROOT, data, "1.17.0", run=run))
        assert len(run.calls) == 1
        assert not (data / "venv" / ".bambu-mcp-version").exists()
    run.assert_all_stdout_to_stderr()


def test_changed_version_reinstalls_and_removes_the_old_venv():
    pl = _pl()
    run = FakeRun()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        _seed(data, "1.15.0")
        (data / "venv" / "old-marker").write_text("")
        pl.ensure_venv(ROOT, data, "1.17.0", run=run)
        assert not (data / "venv" / "old-marker").exists()
        assert len(run.calls) == 2
        assert (data / "venv" / ".bambu-mcp-version").read_text(encoding="utf-8") == "1.17.0"
        run.assert_all_stdout_to_stderr()


def test_equal_version_runs_nothing():
    pl = _pl()
    run = FakeRun()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        _seed(data, "1.17.0")
        py = pl.ensure_venv(ROOT, data, "1.17.0", run=run)
        assert run.calls == []
        assert py == data / "venv" / "bin" / "python3"


def test_main_on_an_old_python_reexecs_with_the_newer_one_and_the_same_args():
    pl = _pl()
    calls = []
    which = lambda name: "/fake/bin/python3.13" if name == "python3.13" else None  # noqa: E731
    with _as(OLD_PYTHON), mock.patch.object(pl.shutil, "which", which), mock.patch("remote_bridge.main") as bridge:
        rc = _returns(lambda: pl.main(["--data", "/unused"], environ=LOCAL, execv=lambda p, a: calls.append((p, a))))
    assert rc == 0
    bridge.assert_not_called()
    assert calls == [
        ("/fake/bin/python3.13", ["/fake/bin/python3.13", str(LAUNCH_PY), "--data", "/unused"])
    ]


def test_main_on_an_old_python_with_none_found_exits_and_creates_nothing():
    pl = _pl()
    calls = []
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        with _as(OLD_PYTHON), mock.patch.object(pl.shutil, "which", lambda name: None), \
                mock.patch("remote_bridge.main") as bridge:
            msg = _exits(lambda: pl.main(["--data", str(data)], environ=LOCAL, execv=lambda p, a: calls.append(p)))
        assert "3.12" in msg
        assert calls == []
        bridge.assert_not_called()
        assert not data.exists()


def test_main_without_data_exits_and_creates_nothing():
    pl = _pl()
    calls = []
    with _as(NEW_PYTHON), mock.patch("remote_bridge.main") as bridge:
        msg = _exits(lambda: pl.main([], environ=LOCAL, execv=lambda p, a: calls.append(p)))
    assert "CLAUDE_PLUGIN_DATA" in msg
    assert calls == []
    bridge.assert_not_called()


def test_main_with_a_current_venv_execs_the_server_and_drops_launcher_flags():
    pl = _pl()
    calls = []
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        _seed(data, pl.read_version(ROOT))
        py = data / "venv" / "bin" / "python3"
        with _as(NEW_PYTHON), mock.patch("remote_bridge.main") as bridge:
            rc = _returns(lambda: pl.main(["--data", str(data), "--extra", "x"], environ=LOCAL, execv=lambda p, a: calls.append((p, a))))
    assert rc == 0
    bridge.assert_not_called()
    assert calls == [(str(py), [str(py), str(ROOT / "server.py"), "--extra", "x"])]


def test_setup_prints_ready_on_stderr_and_starts_nothing():
    pl = _pl()
    calls = []
    out, err = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        _seed(data, pl.read_version(ROOT))
        with _as(NEW_PYTHON), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("remote_bridge.main") as bridge:
            rc = _returns(lambda: pl.main(["--setup", "--data", str(data)], environ=LOCAL, execv=lambda p, a: calls.append(p)))
        bridge.assert_not_called()
    assert rc == 0
    assert calls == []
    assert out.getvalue() == ""
    assert "bambu-mcp: ready" in err.getvalue()


def test_setup_child_process_with_no_data_folder_writes_nothing_to_stdout():
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_DATA"}
    env["BAMBU_MCP_MODE"] = "local"
    done = subprocess.run(
        [sys.executable, str(LAUNCH_PY), "--setup"], capture_output=True, text=True, env=env,
        stdin=subprocess.DEVNULL, timeout=30,
    )
    assert done.stdout == ""
    assert done.returncode == 1
    assert "CLAUDE_PLUGIN_DATA" in done.stderr, done.stderr


def test_setup_child_process_with_blank_mode_stops_before_any_install():
    pl = _pl()
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PLUGIN_DATA", "BAMBU_MCP_REMOTE_URL")}
    env["BAMBU_MCP_MODE"] = ""
    with tempfile.TemporaryDirectory() as tmp:
        _seed(Path(tmp), pl.read_version(ROOT))
        done = subprocess.run([sys.executable, str(LAUNCH_PY), "--setup", "--data", tmp],
                              capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=30)
    assert done.stdout == "" and done.returncode == 1
    assert NO_MODE_MSG in done.stderr, done.stderr


def test_a_stop_comes_before_the_bridge_is_imported():
    pl = _pl()
    for env in ({}, {"BAMBU_MCP_MODE": "remote"}, {"BAMBU_MCP_MODE": "both"}):
        sys.modules.pop("remote_bridge", None)
        with mock.patch.object(sys, "stdin", io.StringIO("")):  # a wrong branch must end, not wait
            _exits(lambda: pl.main(["--data", "/unused"], environ=env, execv=lambda p, a: None))
        assert "remote_bridge" not in sys.modules, env


def test_the_documents_name_the_mode_for_each_way_to_start():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "claude plugin install bambu-mcp@bambu-mcp --config mode=local" in readme
    assert "--config mode=remote --config server_url=" in readme
    assert "BAMBU_MCP_MODE=local python3 plugin_launch.py --setup" in readme
    assert "from before 1.23.0" in readme
    assert "In remote mode the plugin starts nothing local" in readme
    privacy = " ".join((ROOT / "PRIVACY.md").read_text(encoding="utf-8").split())
    assert "In local mode the address and the token are not used" in privacy


def test_launcher_source_never_writes_to_stdout():
    text = LAUNCH_PY.read_text(encoding="utf-8")
    for line in text.splitlines():
        if "print(" in line:
            assert "file=sys.stderr" in line, line
    assert "sys.stdout" not in text


def test_the_privacy_file_covers_what_the_plugin_adds():
    text = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    for words in ("hooks/design_trigger.py", "It stores nothing, writes no file and contacts no host",
                  "plugin_launch.py", "install_pythonscad.sh", "fetches the PythonSCAD source",
                  "the log and the uploads go in the plugin's data folder"):
        assert words in text, words


def test_the_manifest_user_config_has_exactly_three_options_and_only_the_allowed_keys():
    config = _load(f"{PLUGIN_DIR}/plugin.json")["userConfig"]
    assert list(config) == ["mode", "server_url", "server_token"]
    allowed = {"type", "title", "description", "default", "sensitive"}
    for option in config.values():
        assert set(option) <= allowed, option
    assert config["mode"]["default"] == ""
    assert "local runs the printer server on this computer" in config["mode"]["description"]
    assert "Leave empty only when a Server address is set" in config["mode"]["description"]
    assert config["server_url"]["description"].endswith("Not used in local mode.")
    assert config["server_token"]["description"].endswith("Not used in local mode.")
    assert not config["mode"].get("sensitive", False)
    assert config["server_token"]["sensitive"] is True
    assert not config["server_url"].get("sensitive", False)


def test_remote_url_is_empty_for_a_missing_blank_or_unfilled_value():
    pl = _pl()
    assert pl.remote_url({}) == ""
    assert pl.remote_url({"BAMBU_MCP_REMOTE_URL": "   "}) == ""
    assert pl.remote_url({"BAMBU_MCP_REMOTE_URL": "${user_config.server_url}"}) == ""
    assert pl.remote_url({"BAMBU_MCP_REMOTE_URL": " https://x.example/mcp "}) == "https://x.example/mcp"


def test_main_with_a_remote_address_calls_the_bridge_and_no_local_setup():
    pl = _pl()
    env = {"BAMBU_MCP_REMOTE_URL": "http://127.0.0.1:1/mcp"}
    with mock.patch("remote_bridge.main", return_value=7) as bridge, \
            mock.patch.object(pl, "ensure_venv") as venv, \
            mock.patch.object(pl, "find_python") as finder, \
            mock.patch.object(pl.os, "execv") as execv:
        rc = _returns(lambda: pl.main(["--data", "/unused"], environ=env, execv=execv))
    assert rc == 7
    bridge.assert_called_once_with(environ=env)
    venv.assert_not_called()
    finder.assert_not_called()
    execv.assert_not_called()


def test_setup_with_a_remote_address_prints_remote_mode_and_returns_zero():
    pl = _pl()
    err = io.StringIO()
    with contextlib.redirect_stderr(err), mock.patch.object(pl, "ensure_venv") as venv:
        rc = _returns(lambda: pl.main(["--setup"], environ={"BAMBU_MCP_REMOTE_URL": "https://x.example/mcp"}))
    assert rc == 0
    venv.assert_not_called()
    assert "bambu-mcp: remote mode, nothing to set up" in err.getvalue()


def test_mode_local_with_no_address_returns_local():
    assert _returns(lambda: _pl().launch_mode(_env("local"))) == "local"


def test_mode_local_with_an_address_returns_local():
    assert _returns(lambda: _pl().launch_mode(_env("local", REMOTE_ADDRESS))) == "local"


def test_mode_remote_with_an_address_returns_remote():
    assert _returns(lambda: _pl().launch_mode(_env("remote", REMOTE_ADDRESS))) == "remote"


def test_mode_remote_with_no_address_stops_with_its_exact_message():
    assert _exits(lambda: _pl().launch_mode(_env("remote"))) == "bambu-mcp: Mode is remote but no Server address is set. Set the plugin's Server address."


def test_blank_mode_with_an_address_returns_remote():
    assert _returns(lambda: _pl().launch_mode(_env("", REMOTE_ADDRESS))) == "remote"
    assert _returns(lambda: _pl().launch_mode(_env(None, REMOTE_ADDRESS))) == "remote"


def test_blank_mode_with_no_address_stops_with_its_exact_message():
    assert _exits(lambda: _pl().launch_mode(_env(""))) == NO_MODE_MSG
    assert _exits(lambda: _pl().launch_mode(_env())) == NO_MODE_MSG


def test_an_unfilled_mode_counts_as_blank_with_and_without_an_address():
    assert _returns(lambda: _pl().launch_mode(_env(UNFILLED, REMOTE_ADDRESS))) == "remote"
    assert _exits(lambda: _pl().launch_mode(_env(UNFILLED))) == NO_MODE_MSG


def test_mode_is_read_without_case_or_surrounding_spaces():
    assert _returns(lambda: _pl().launch_mode(_env("Local"))) == "local"
    assert _returns(lambda: _pl().launch_mode(_env(" REMOTE ", REMOTE_ADDRESS))) == "remote"


def test_any_other_mode_text_stops_with_and_without_an_address():
    assert _exits(lambda: _pl().launch_mode(_env("both"))) == "bambu-mcp: Mode must be local or remote."
    assert _exits(lambda: _pl().launch_mode(_env("both", REMOTE_ADDRESS))) == "bambu-mcp: Mode must be local or remote."


def test_every_stop_calls_nothing_and_writes_nothing_to_stdout():
    pl = _pl()
    for env in (_env("remote"), _env(""), _env("both"), _env(UNFILLED)):
        out = io.StringIO()
        with mock.patch.object(pl, "find_python") as finder, mock.patch.object(pl, "ensure_venv") as venv, \
                mock.patch.object(pl, "data_dir") as data, mock.patch.object(pl.os, "execv") as execv, \
                mock.patch("remote_bridge.main") as bridge, contextlib.redirect_stdout(out):
            _exits(lambda: pl.main([], environ=env, execv=execv))
        for spy in (finder, venv, data, execv, bridge):
            spy.assert_not_called()
        assert out.getvalue() == "", out.getvalue()


def test_mode_local_with_an_address_runs_the_local_branch_and_never_calls_the_bridge():
    pl = _pl()
    calls = []
    env = _env("local", REMOTE_ADDRESS)
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        _seed(data, pl.read_version(ROOT))
        with _as(NEW_PYTHON), mock.patch("remote_bridge.main") as bridge:
            rc = _returns(lambda: pl.main(["--data", str(data)], environ=env, execv=lambda p, a: calls.append(p)))
    assert rc == 0
    bridge.assert_not_called()
    assert calls == [str(data / "venv" / "bin" / "python3")]


def test_setup_with_blank_mode_and_no_address_stops_the_same_way():
    pl = _pl()
    calls = []
    with mock.patch.object(pl, "ensure_venv") as venv, mock.patch.object(pl, "find_python") as finder, \
            mock.patch("remote_bridge.main") as bridge:
        msg = _exits(lambda: pl.main(["--setup", "--data", "/unused"], environ={}, execv=lambda p, a: calls.append(p)))
    venv.assert_not_called()
    finder.assert_not_called()
    bridge.assert_not_called()
    assert msg == NO_MODE_MSG
    assert calls == []


if __name__ == "__main__":
    import traceback

    failed = 0
    for tname, fn in sorted(globals().items()):
        if tname.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {tname}")
            except (Exception, SystemExit):
                failed += 1
                print(f"FAIL {tname}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
