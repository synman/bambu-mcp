"""The camera-and-charts skill states numbers, names and limits that the code owns.

Each test reads the skill text and the code value and compares them, so either side drifting turns it
red. BAMBU_SKILL_DIR points the text side at a copy of the skill, to prove a test can fail.
Nothing here touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_skill_camera_and_charts.py
"""

import inspect
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
# The skill states the defaults, so a server setting in this environment must not move them.
for _var in ("BAMBU_PORT_POOL_START", "BAMBU_PORT_POOL_END"):
    os.environ.pop(_var, None)

import admin_gate  # noqa: E402
import api_server  # noqa: E402
import data_collector  # noqa: E402
import port_pool  # noqa: E402
from camera import job_monitor, mjpeg_server, mse_relay, plate_view, protocol, rtsps_stream, tcp_stream  # noqa: E402
from tools import _registry, _response, camera, charts, url_factory  # noqa: E402

SKILL = Path(os.environ.get("BAMBU_SKILL_DIR", ROOT / "skills" / "camera-and-charts"))


def _text(name="SKILL.md"):
    return (SKILL / name).read_text()


def _flat(name="SKILL.md"):
    return " ".join(_text(name).split())


def _says(phrase, name="SKILL.md"):
    assert phrase in _flat(name), f"{name} no longer says: {phrase}"


def _ticked(chunk):
    return set(re.findall(r"`([^`]+)`", chunk))


def test_frontmatter_and_size():
    head = _text().split("---\n")[1]
    keys = [line.split(":")[0] for line in head.strip().splitlines()]
    assert keys == ["name", "description"], keys
    assert "name: camera-and-charts" in head
    assert len(head.split("description: ", 1)[1].strip()) < 900
    assert len(_text().splitlines()) < 250
    for ref in re.findall(r"\]\((references/[^)]+)\)", _text()):
        assert (SKILL / ref).is_file(), ref


def test_every_named_tool_exists():
    named = set()
    for f in [SKILL / "SKILL.md", *SKILL.glob("references/*.md")]:
        named |= set(re.findall(
            r"`((?:get|set|open|start|stop|view|send|render|list|analyze)_[a-z0-9_]+)[`(]", f.read_text()))
    missing = named - set(_registry.ANNOTATIONS)
    assert not missing, missing


def test_resolutions_and_quality_range():
    line = re.search(r"Allowed: (.*?)\. `quality`", _flat()).group(1)
    assert _ticked(line) == set(camera._RESOLUTION_MAP)
    _says(f"`quality` is a whole number from {api_server._SNAPSHOT_QUALITY_MIN} to "
          f"{api_server._SNAPSHOT_QUALITY_MAX}")
    sig = inspect.signature(url_factory.get_snapshot).parameters
    _says(f"The defaults are `{sig['resolution'].default}` and {sig['quality'].default}")


def test_profiles_match_the_tool_docstring():
    doc = url_factory.get_snapshot.__doc__
    code = dict((n, (r, q)) for n, r, q in
                re.findall(r'^\s*(\w+)\s+resolution="(\w+)"\s+quality=(\d+)', doc, re.M))
    skill = dict((n, (r, q)) for n, r, q in
                 re.findall(r"^\| (\w+) \| `(\w+)` \| (\d+) \|", _text(), re.M))
    assert skill == code and len(code) == 5, (skill, code)


def test_resize_keeps_the_shape():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1680, 1080)).save(buf, format="JPEG")
    out = Image.open(io.BytesIO(camera._resize_camera_frame(buf.getvalue(), "720p", 75)))
    assert out.size == (1120, 720)
    small = io.BytesIO()
    Image.new("RGB", (640, 480)).save(small, format="JPEG")
    assert Image.open(io.BytesIO(camera._resize_camera_frame(small.getvalue(), "720p", 75))).size == (640, 480)
    for label, dims in camera._RESOLUTION_MAP.items():
        if dims:
            assert abs(dims[0] / dims[1] - 16 / 9) < 0.01, label
    _says("1680x1080 H2D frame at `720p` comes back 1120x720")


def test_snapshot_timeouts():
    r = inspect.signature(rtsps_stream.capture_frame).parameters["timeout"].default
    t = inspect.signature(tcp_stream.capture_frame).parameters["timeout"].default
    _says(f"({r:.0f} s timeout for RTSPS, {t:.0f} s for TCP-TLS)")


def test_models_by_protocol():
    rows = dict(re.findall(r"^\| `(rtsps|tcp_tls)` \(port \d+\) \| ([^|]+) \|",
                           _text("references/camera.md"), re.M))
    assert set(rows["rtsps"].strip().split(", ")) == {m.name for m in protocol.RTSPS_MODELS}
    assert set(rows["tcp_tls"].strip().split(", ")) == {m.name for m in protocol.TCP_TLS_MODELS}
    assert f":{322}/" in inspect.getsource(protocol.get_rtsps_url) and "(port 322)" in _text("references/camera.md")
    assert "6000" in inspect.getsource(tcp_stream.capture_frame) and "(port 6000)" in _text("references/camera.md")


def test_a1_picture_direction():
    said = "left of the picture is the front of the bed and the right is the back"
    assert said in plate_view.FACING["Bambu Lab A1"]
    _says(said, "references/camera.md")


def test_stream_lifetime_and_routes():
    _says(f"stops itself {mjpeg_server._IDLE_STOP_S:.0f} s after the last video viewer leaves")
    _says(f"the relay has {mse_relay._START_TIMEOUT:.0f} s to start")
    assert 'idle_stop=protocol == "rtsps"' in inspect.getsource(camera.start_stream)
    served = inspect.getsource(mjpeg_server._StreamHandler.do_GET)
    for route in ("snapshot", "status", "stats", "thumbnail", "layout", "job_state", "failure_picture"):
        assert f'"/{route}"' in served and f"`{route}`" in _text(), route
    assert "FAILURE WATCH" in _text() and "FAILURE WATCH" in inspect.getsource(mjpeg_server)
    _says("`job_state` (the failure watch's reading, its history and the printer's detectors, JSON)")
    _says("`failure_picture` (its last judged picture as JPEG; 204 while there is none)")
    assert '("", allocated_port)' in inspect.getsource(mjpeg_server.MJPEGServer.start)
    _says("listens on all network interfaces with no authentication")


def test_history_fields_and_window():
    ref = _text("references/history.md")
    telemetry = ref.split("Telemetry (", 1)[1].split("Failure watch (", 1)[0]
    fields = set()
    for first_cell in re.findall(r"^\| (`[^|]+) \|", telemetry, re.M):
        fields |= _ticked(first_cell)
    assert fields == set(data_collector.PrinterDataCollector.COLLECTION_NAMES), fields
    health = ref.split("Failure watch (", 1)[1].split("Names are exact", 1)[0]
    watch_fields = set()
    for first_cell in re.findall(r"^\| (`[^|]+) \|", health, re.M):
        watch_fields |= _ticked(first_cell)
    assert watch_fields == set(api_server._HEALTH_FIELDS), watch_fields
    minutes = data_collector._RETENTION_SECONDS // 60
    _says(f"rolling {minutes} minutes", "references/history.md")
    assert job_monitor.HISTORY_ROWS == 360
    _says(f"at most its {job_monitor.HISTORY_ROWS} newest records", "references/history.md")


def test_ports():
    pool = port_pool.PortPool()
    _says(f"one pool, {pool._start} to {pool._end} unless")
    from tools.system import get_server_info
    result = inspect.getsource(get_server_info).split("result = {", 1)[1].split("}")[0]
    keys = set(re.findall(r'"(\w+)":\s', result))
    listed = _flat().split("`get_server_info()` returns", 1)[1].split("- The REST API", 1)[0]
    named = {t for t in _ticked(listed) if re.fullmatch(r"\w+", t)}
    assert keys and named == keys, (named, keys)


def test_compression():
    _says(f"a reply over {_response._MIN_COMPRESS_SIZE} characters")
    src = inspect.getsource(_response.compress_if_large)
    for key in ("compressed", "encoding", "original_size_bytes", "compressed_size_bytes", "data"):
        assert f'"{key}"' in src and key in _flat(), key
    assert '"gzip+base64"' in src
    _says('"encoding": "gzip+base64"')
    from tools import filament, files, state
    for fn in (state.get_printer_state, files.list_sdcard_files, filament.get_filament_catalog):
        assert "compress_if_large(" in inspect.getsource(fn), fn.__name__
        assert f"`{fn.__name__}`" in _text()


def test_image_tiers():
    tiers = _response.IMAGE_QUALITY_TIERS
    for name in ("preview", "standard"):
        w, h, _q = tiers[name]
        _says(f"`{name}` (max {w}x{h}")
    assert set(tiers) == {"preview", "standard", "full"}


def test_dashboard_refresh_and_admin_gate():
    assert "setInterval(refresh, 30000)" in inspect.getsource(charts._assemble_html)
    _says("refreshes every 30 s")
    assert admin_gate.REST_PRIVATE == {"/api/dump_log", "/api/upload_file_to_host",
                                       "/api/download_file_from_printer"}
    assert admin_gate.rest_refusal("GET", "/api/snapshot", None) is None
    _says("Snapshot, chart, plate and history reads stay open")


def test_error_names():
    src = inspect.getsource(url_factory) + inspect.getsource(camera)
    for err in ("not_connected", "invalid_resolution", "invalid_quality", "invalid_category",
                "no_camera", "stream_failed", "no_result"):
        assert f'"{err}"' in src, err
        assert err in _text() + _text("references/history.md"), err


def test_every_tool_named_in_the_camera_skill_is_registered():
    from tools._registry import ANNOTATIONS
    verbs = r"(?:get|set|open|view|start|stop|render|analyze)_[a-z0-9_]+"
    named = set(re.findall(rf"`({verbs})[`(]", _text() + _text("references/history.md")))
    assert len(named) > 8
    assert not named - set(ANNOTATIONS), named - set(ANNOTATIONS)


def test_the_skill_says_the_chart_titles_of_an_ended_job_and_the_plate_view():
    _says("Failure Reading. Past job: <job name>. Now: <state>")
    _says("Failure drivers. Past job")
    _says("Failure drivers. Now: <state>")
    _says("view of the plate")
    _says("No camera fit for this printer")


if __name__ == "__main__":
    import traceback

    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
