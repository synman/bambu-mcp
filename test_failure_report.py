"""The active-job report: analyze_active_job and open_job_state in tools/camera.py, and the REST route that
serves the report.

The session, the camera frame, the detector, the plate pictures, the detector settings and the desktop
launch are fakes. The monitor, its Watch, the failure scoring and the JPEG and PNG encoding are the real
ones. Nothing touches a printer, the network, the daemon or a desktop.

Run directly (no pytest needed):  .venv/bin/python3 test_failure_report.py
"""

import base64
import contextlib
import datetime
import errno
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image  # noqa: E402

import api_server  # noqa: E402
import public_url  # noqa: E402
import session_manager as sm_mod  # noqa: E402
from camera import detector, failure_view, job_monitor  # noqa: E402
from camera.detector import Box, DetectorError  # noqa: E402
from tools import camera as camera_tool  # noqa: E402
from tools import charts  # noqa: E402
from tools.detectors import _detector_texts  # noqa: E402

# The frame has the same shape as the H2D plate picture (1680 x 1080), so the bed check is not "in doubt".
# On this frame a box centred at (84, 54) is on the bed and one at (10, 10) is off it.
W, H = 168, 108
ON_BED = (84, 54)
OFF_BED = (10, 10)
NAME = "report-printer"
_APP = api_server._build_app()
_SPEC = api_server.build_openapi_document(_APP)


def _jpeg(tag: int = 0) -> bytes:
    img = Image.new("RGB", (W, H), (120, 120, 120))
    img.putpixel((0, 0), (tag % 256, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _data_uri(kind: str, data: bytes) -> str:
    return f"data:{kind};base64," + base64.b64encode(data).decode("ascii")


class _Session:
    def __init__(self, bench) -> None:
        self.b = bench

    def get_printer(self, name):
        return None if self.b.no_printer else self.b.printer

    def get_state(self, name):
        return self.b.state

    def get_job(self, name):
        return self.b.job

    def get_config(self, name):
        return None


class Bench:
    """Every input the report reads, and every call it makes. Each knob is a plain attribute."""

    def __init__(self) -> None:
        self.clock = [1000.0]
        self.printer = SimpleNamespace(
            config=SimpleNamespace(hostname="127.0.0.1", printer_model="H2D", access_code="code"),
            speed_level=0, light_state=True)
        self.state = SimpleNamespace(gcode_state="RUNNING", wifi_signal_strength="-43dBm", hms_errors=[])
        self.job = SimpleNamespace(subtask_name="job-1", gcode_file="", plate_num=1, stage_id=255,
                                   current_layer=7, total_layers=12, print_percentage=41,
                                   remaining_minutes=33, wall_start_time=-1, project_info=None)
        self.no_printer = False
        self.protocol = "tcp_tls"
        self.jpeg = _jpeg(1)
        self.captures = 0
        self.capture_raises = None
        self.detector_configured = True
        self.detector_answer = []
        self.detect_calls = 0
        self.port = 8080
        self.settings = {}
        self.plate_calls: list = []
        self.fetch_args: list = []
        self.frame_bases: list = []
        self.thumb_result = {"data_uri": _data_uri("image/png", b"thumb-png")}
        self.topview_result = {"data_uri": _data_uri("image/png", b"layout-png")}
        self.popen = None

    def capture(self, printer):
        self.captures += 1
        if self.capture_raises is not None:
            raise self.capture_raises
        return self.jpeg

    def detect(self, jpeg, frame_base):
        self.detect_calls += 1
        self.frame_bases.append(frame_base)
        if isinstance(self.detector_answer, Exception):
            raise self.detector_answer
        return list(self.detector_answer)

    def settings_tool(self, name):
        return self.settings

    def thumbnail(self, name, file_path, plate_num=None, quality=None):
        self.plate_calls.append("thumbnail")
        self.fetch_args.append((file_path, plate_num))
        return self.thumb_result

    def topview(self, name, file_path, plate_num=None, quality=None):
        self.plate_calls.append("topview")
        self.fetch_args.append((file_path, plate_num))
        return self.topview_result


@contextlib.contextmanager
def bench():
    tmp = Path(tempfile.mkdtemp(prefix="failreport-"))
    b = Bench()
    saved_dir = job_monitor._PERSIST_DIR
    job_monitor._PERSIST_DIR = tmp
    session = _Session(b)
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(camera_tool, "session_manager", session))
        stack.enter_context(mock.patch.object(sm_mod, "session_manager", session))
        stack.enter_context(mock.patch.object(camera_tool, "_capture_jpeg", b.capture))
        stack.enter_context(mock.patch.object(camera_tool, "get_protocol", lambda printer: b.protocol))
        stack.enter_context(mock.patch.object(detector, "configured", lambda: b.detector_configured))
        stack.enter_context(mock.patch.object(detector, "detect", b.detect))
        stack.enter_context(mock.patch.object(api_server, "get_port", lambda: b.port))
        stack.enter_context(mock.patch.object(public_url, "base", lambda port: f"http://127.0.0.1:{port}"))
        stack.enter_context(mock.patch("tools.detectors.get_detector_settings", b.settings_tool))
        stack.enter_context(mock.patch("tools.files.get_plate_thumbnail", b.thumbnail))
        stack.enter_context(mock.patch("tools.files.get_plate_topview", b.topview))
        b.popen = stack.enter_context(mock.patch.object(camera_tool.subprocess, "Popen"))
        try:
            yield b
        finally:
            job_monitor._monitors.pop(NAME, None)
            job_monitor._PERSIST_DIR = saved_dir
            shutil.rmtree(tmp, ignore_errors=True)


def _monitor(b, name: str = NAME):
    """A real monitor, registered as the app registers it, on the bench clock."""
    mon = job_monitor._PrinterMonitor(name, clock=lambda: b.clock[0])
    job_monitor._monitors[name] = mon
    return mon


def _start_run(b, mon) -> None:
    """The job starts: the watch starts over and the run id is settled."""
    mon.on_update()
    with mon._lock:
        generation = mon._job_generation
    mon._settle_run(generation, b.job)


def _judge(mon, boxes: list, jpeg: bytes | None = None) -> None:
    """One judged frame in the monitor, scored and marked as its tick scores and marks it."""
    score, marked = failure_view.marked(boxes, "Bambu Lab H2D", (W, H))
    with mon._lock:
        generation = mon._job_generation
    mon._feed(generation, "judged", score, jpeg=jpeg or _jpeg(2), boxes=marked, size=(W, H))


@contextlib.contextmanager
def _capturing(logger_name: str):
    lines: list = []

    class Lines(logging.Handler):
        def emit(self, record) -> None:
            lines.append((record.levelname, record.getMessage()))

    handler = Lines()
    logger = logging.getLogger(logger_name)
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


_KEYS = {
    "state", "reason", "stage", "detail", "judged", "lift", "print_lift", "run_id",
    "frame_score", "boxes", "frame_width", "frame_height", "frame_error",
    "job_name", "gcode_state", "layer", "total_layers", "progress_pct", "remaining_min",
    "layer_stall_minutes", "telemetry_age_s", "printer_detectors", "last", "timestamp",
}


def _analyze(b, categories=None) -> dict:
    return camera_tool.analyze_active_job(NAME, categories=categories)


def _assert_distinct(values: dict) -> None:
    seen = {}
    for key, value in values.items():
        assert value not in seen, f"{key} and {seen[value]} both read {value!r}"
        seen[value] = key


# --- the table: a good answer, and every way the report can be empty -------------------------


def test_a_good_answer_reports_the_monitor_and_the_fresh_picture_with_values_that_differ():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.3, *ON_BED, 10, 10)])                # the monitor's own frame, not the one judged now
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10), Box(0.4, 60, 40, 10, 10)]
        b.settings = {
            "spaghetti_detector": {"enabled": True, "sensitivity": "low", "supported": True},
            "airprinting_detector": {"enabled": False, "sensitivity": "medium", "supported": True},
            "purgechutepileup_detector": {"enabled": True, "sensitivity": "high", "supported": True},
            "nozzleclumping_detector": {"enabled": True, "supported": False},
        }
        r = _analyze(b)
        watch = job_monitor.get_watch(NAME)
        mon.on_update()  # a telemetry update: the age and the stall are now measured
        r_later = _analyze(b)
    assert "error" not in r, r
    assert set(r) >= _KEYS, sorted(_KEYS - set(r))
    for key in ("state", "reason", "judged", "lift", "print_lift", "run_id"):
        assert r[key] == watch[key], (key, r[key], watch[key])
    assert r["state"] == "starting" and r["reason"] == "" and r["judged"] == 1, r
    assert r["lift"] != r["print_lift"], r
    assert abs(r["frame_score"] - 1.3) < 1e-9 and r["frame_score"] != watch["frame_score"], r
    assert [bx["on_bed"] for bx in r["boxes"]] == [True, True], r["boxes"]
    assert (r["frame_width"], r["frame_height"]) == (W, H), r
    assert r["frame_error"] is None
    _assert_distinct({"layer": r["layer"], "total_layers": r["total_layers"],
                      "progress_pct": r["progress_pct"], "remaining_min": r["remaining_min"]})
    assert (r["job_name"], r["gcode_state"]) == ("job-1", "RUNNING"), r
    assert r_later["telemetry_age_s"] is not None and r_later["layer_stall_minutes"] is not None, r_later
    assert r["printer_detectors"] == {"spaghetti_detector": "on, low", "airprinting_detector": "off",
                                      "purgechutepileup_detector": "on, high"}, r["printer_detectors"]
    assert r["last"] is None, "a reading of the run that is still going has no past"
    when = datetime.datetime.fromisoformat(r["timestamp"])
    assert when.utcoffset() == datetime.timedelta(0), r["timestamp"]


def test_no_detector_set_up_gives_a_report_with_frame_error_and_no_judgement():
    with bench() as b:
        b.detector_configured = False
        r = _analyze(b)
    assert r["frame_error"] == "no detector is set up", r
    assert r["frame_score"] is None and r["boxes"] is None, r
    assert (r["frame_width"], r["frame_height"]) == (W, H), r
    assert b.detect_calls == 0 and r["state"] == "not_watching", r


def test_a_detector_failure_is_a_frame_error_and_the_report_still_comes():
    with bench() as b:
        b.detector_answer = DetectorError("the detector did not answer for test")
        r = _analyze(b, ["X", "C"])
    assert r["frame_error"] == "the detector did not answer for test", r
    assert r["frame_score"] is None and r["boxes"] is None, r
    assert r["gcode_state"] == "RUNNING" and r["job_name"] == "job-1", r
    assert r["picture_jpg"] is not None and r["raw_jpg"] is not None, r


def test_an_unexpected_detector_exception_is_logged_at_warning_by_type_and_the_report_still_comes():
    with bench() as b, _capturing("bambu_mcp.tools.camera") as lines:
        b.detector_answer = RuntimeError("a secret the log must not show")
        r = _analyze(b)
    assert r["frame_error"] == "the detector call failed (RuntimeError)", r
    warnings = [text for level, text in lines if level == "WARNING"]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0], lines
    assert "a secret the log must not show" not in warnings[0], warnings


def test_a_model_with_no_camera_is_an_error_and_no_capture_is_made():
    with bench() as b:
        b.protocol = "none"
        r = _analyze(b)
        assert b.captures == 0
    assert r == {"error": "no_camera", "detail": "This printer model does not have a camera"}, r


def test_a_printer_not_connected_is_an_error_and_no_capture_is_made():
    with bench() as b:
        b.no_printer = True
        r = _analyze(b)
        assert b.captures == 0
    assert r == {"error": f"Printer '{NAME}' not connected"}, r


def test_a_capture_failure_is_a_stream_failed_error_logged_at_error():
    with bench() as b, _capturing("bambu_mcp.tools.camera") as lines:
        b.capture_raises = ConnectionError("no frame for test")
        r = _analyze(b)
    assert r == {"error": "stream_failed", "detail": "no frame for test"}, r
    assert [level for level, _ in lines if level in ("WARNING", "ERROR")] == ["ERROR"], lines


def test_no_monitor_gives_the_defaults_and_the_session_job():
    with bench() as b:
        r = _analyze(b)
    assert r["state"] == "not_watching" and r["reason"] == "waiting", r
    assert r["stage"] is None and r["detail"] is None and r["run_id"] is None, r
    assert r["judged"] == 0 and r["lift"] is None and r["print_lift"] is None, r
    assert r["last"] is None and r["layer_stall_minutes"] is None and r["telemetry_age_s"] is None, r
    _assert_distinct({"layer": r["layer"], "total_layers": r["total_layers"],
                      "progress_pct": r["progress_pct"], "remaining_min": r["remaining_min"]})
    assert (r["job_name"], r["gcode_state"]) == ("job-1", "RUNNING"), r
    assert r["frame_score"] == 0.0, r


def test_an_idle_printer_shows_the_past_run_as_last_without_its_boxes():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.3, *ON_BED, 10, 10)])
        b.state.gcode_state = "IDLE"
        r = _analyze(b)
    assert r["gcode_state"] == "IDLE", r
    last = r["last"]
    assert last is not None and last["past"] is True, r
    assert "boxes" not in last, last
    assert last["frame_score"] == 0.3 and last["job_name"] == "job-1", last
    assert last["state"] == "starting" and last["judged_at"], last


# --- categories ------------------------------------------------------------------------------


def test_the_default_category_is_X_alone_and_is_the_picture_with_its_boxes():
    with bench() as b:
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10)]
        r = _analyze(b)
    assert set(r) - _KEYS == {"picture_jpg"}, sorted(set(r) - _KEYS)
    assert Image.open(io.BytesIO(base64.b64decode(r["picture_jpg"].split(",", 1)[1]))).size == (W, H)


def test_X_with_no_judged_boxes_is_the_plain_picture_made_by_the_same_function():
    with bench() as b:
        b.detector_answer = []
        r = _analyze(b, ["X"])
        plain = failure_view.boxed_jpeg(b.jpeg, [])
    assert r["picture_jpg"] == _data_uri("image/jpeg", plain), "no box, yet the picture differs from the plain one"


def test_X_with_a_box_is_not_the_plain_picture():
    with bench() as b:
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10)]
        with_box = _analyze(b, ["X"])
        plain = failure_view.boxed_jpeg(b.jpeg, [])
    assert with_box["picture_jpg"] != _data_uri("image/jpeg", plain), "the box was not drawn"


def test_C_alone_is_the_camera_jpeg_unchanged():
    with bench() as b:
        r = _analyze(b, ["C"])
        jpeg = b.jpeg
    assert set(r) - _KEYS == {"raw_jpg"}, sorted(set(r) - _KEYS)
    assert r["raw_jpg"] == _data_uri("image/jpeg", jpeg), "the camera's JPEG was changed"


def test_P_alone_fetches_the_two_plate_pictures_and_they_differ():
    with bench() as b:
        b.job.gcode_file = "job.3mf"
        r = _analyze(b, ["P"])
    assert set(r) - _KEYS == {"project_thumbnail_png", "project_layout_png"}, sorted(set(r) - _KEYS)
    assert r["project_thumbnail_png"] == b.thumb_result["data_uri"], r
    assert r["project_layout_png"] == b.topview_result["data_uri"], r
    assert r["project_thumbnail_png"] != r["project_layout_png"]
    assert b.plate_calls == ["thumbnail", "topview"], b.plate_calls


def test_no_plate_is_fetched_unless_P_is_asked_for():
    with bench() as b:
        b.job.gcode_file = "job.3mf"
        _analyze(b)
        _analyze(b, ["X", "C"])
        assert b.plate_calls == [], b.plate_calls


def test_all_three_categories_give_each_picture_with_a_value_of_its_own():
    with bench() as b:
        b.job.gcode_file = "job.3mf"
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10)]
        r = _analyze(b, ["x", "c", "P"])
    pictures = {k: r[k] for k in ("picture_jpg", "raw_jpg", "project_thumbnail_png", "project_layout_png")}
    assert all(v is not None for v in pictures.values()), pictures
    _assert_distinct(pictures)


def test_a_wrong_letter_is_refused_before_any_capture():
    with bench() as b:
        r = _analyze(b, ["X", "Z"])
        assert b.captures == 0 and b.detect_calls == 0, (b.captures, b.detect_calls)
    assert r == {"error": "invalid_category", "detail": "use X, C or P"}, r


def test_a_picture_that_cannot_be_drawn_is_None_and_logged_at_warning():
    with bench() as b, _capturing("bambu_mcp.tools.camera") as lines, \
            mock.patch.object(failure_view, "boxed_jpeg", side_effect=ValueError("no size fits")):
        r = _analyze(b, ["X", "C"])
    assert r["picture_jpg"] is None and r["raw_jpg"] is not None, r
    warnings = [text for level, text in lines if level == "WARNING"]
    assert len(warnings) == 1 and "ValueError" in warnings[0], lines


def test_a_plate_picture_that_cannot_be_made_is_None_and_logged_at_warning():
    with bench() as b, _capturing("bambu_mcp.tools.camera") as lines:
        b.job.gcode_file = "job.3mf"
        b.thumb_result = {"error": "no thumbnail for test"}
        r = _analyze(b, ["P"])
    assert r["project_thumbnail_png"] is None and r["project_layout_png"] is not None, r
    assert any(level == "WARNING" and "project_thumbnail_png" in text for level, text in lines), lines


# --- the box on and off the bed --------------------------------------------------------------


def test_a_box_off_the_bed_is_listed_but_not_scored():
    with bench() as b:
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10), Box(0.5, *OFF_BED, 4, 4)]
        r = _analyze(b)
    assert [bx["on_bed"] for bx in r["boxes"]] == [True, False], r["boxes"]
    assert abs(r["frame_score"] - 0.9) < 1e-9, r["frame_score"]


# --- the monitor is read, never fed ----------------------------------------------------------


def test_the_monitor_is_the_same_before_and_after_a_call():
    def view():
        watch = dict(job_monitor.get_watch(NAME))
        watch.pop("telemetry_age_s"), watch.pop("layer_stall_minutes")  # measured on the real clock
        return watch, job_monitor.get_watch_history(NAME), job_monitor._persist_path(NAME).read_bytes()

    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.3, *ON_BED, 10, 10)])
        before = view()
        reading, camera = mon._watch.reading, mon._watch.camera
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10)]
        _analyze(b, ["X", "C", "P"])
        after = view()
        assert mon._watch.reading is reading and mon._watch.camera == camera, "the Watch changed"
    assert before[0] == after[0], (before[0], after[0])
    assert before[1] == after[1], "the history changed"
    assert before[2] == after[2], "the health file changed"


# --- open_job_state --------------------------------------------------------------------------


def _open(b, name: str = NAME, desktop: str = "1") -> dict:
    with mock.patch.dict(os.environ, {"BAMBU_MCP_OPEN_BROWSER": desktop}):
        return camera_tool.open_job_state(name)


def test_open_job_state_writes_the_picture_and_opens_it_on_a_desktop():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.7, *ON_BED, 10, 10)], jpeg=_jpeg(3))
        picture = job_monitor.get_watch_picture(NAME)
        watch = job_monitor.get_watch(NAME)
        r = _open(b)
        path = Path(r["paths"][0])
        written = path.read_bytes()
        path.unlink()
    assert r["opened"] == 1 and len(r["urls"]) == 1 and r["paths"] == [f"/tmp/bambu_job_state_{NAME}.jpg"], r
    b.popen.assert_called_once_with(["open", str(path)])
    assert written == picture, "the file is not the last judged picture"
    assert (r["state"], r["reason"], r["lift"]) == (watch["state"], watch["reason"], watch["lift"]), r
    assert r["frame_score"] == 0.7 and r["judged_at"] and r["job_name"] == "job-1" and r["past"] is False, r
    assert "composite_path" not in r and "error" not in r, r


def test_open_job_state_with_no_desktop_opens_nothing_and_gives_the_link():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.7, *ON_BED, 10, 10)])
        r = _open(b, desktop="0")
        Path(r["paths"][0]).unlink()
    assert r["opened"] == 0 and len(r["urls"]) == 1 and r["urls"][0], r
    b.popen.assert_not_called()


def test_open_job_state_with_no_picture_is_no_result():
    with bench() as b:
        no_monitor = _open(b)
        mon = _monitor(b)
        _start_run(b, mon)
        no_judgement = _open(b)
    for r in (no_monitor, no_judgement):
        assert set(r) == {"error", "detail"} and r["error"] == "no_result" and r["detail"], r


def test_open_job_state_shows_a_picture_from_a_past_job_and_says_so():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.55, *ON_BED, 10, 10)], jpeg=_jpeg(4))
        b.state.gcode_state = "FINISH"
        expected = job_monitor.get_watch_picture(NAME)
        r = _open(b)
        written = Path(r["paths"][0]).read_bytes()
        Path(r["paths"][0]).unlink()
    assert r["past"] is True and r["frame_score"] == 0.55, r
    assert written == expected, "the past picture was not written"


def test_open_job_state_names_a_printer_with_a_space_and_a_slash_in_a_file_safe_way():
    name = "Bay 2/left"
    with bench() as b:
        mon = _monitor(b, name)
        _start_run(b, mon)
        _judge(mon, [Box(0.4, *ON_BED, 10, 10)])
        r = _open(b, name=name)
        path = Path(r["paths"][0])
        exists = path.exists()
        path.unlink(missing_ok=True)
        job_monitor._monitors.pop(name, None)
    assert r["paths"] == ["/tmp/bambu_job_state_Bay 2%2Fleft.jpg"], r["paths"]
    assert exists and path.parent == Path("/tmp"), path


# --- the route and the published parameters --------------------------------------------------


def test_the_route_gives_the_same_keys_and_values_as_the_tool():
    with bench() as b, mock.patch.object(api_server, "_get_printer", lambda args=None: (b.printer, NAME)):
        b.job.gcode_file = "job.3mf"
        b.detector_answer = [Box(0.9, *ON_BED, 10, 10), Box(0.5, *OFF_BED, 4, 4)]
        tool = _analyze(b, ["X", "C", "P"])
        resp = _APP.test_client().get(f"/api/analyze_active_job?printer={NAME}&categories=X,C,P")
    body = json.loads(resp.data)
    assert resp.status_code == 200, body
    tool.pop("timestamp"), body.pop("timestamp")
    assert body == tool, sorted(k for k in set(body) ^ set(tool))
    assert {"picture_jpg", "raw_jpg", "project_thumbnail_png", "project_layout_png"} <= set(body)


def test_the_route_publishes_printer_and_categories_only():
    params = _SPEC["paths"]["/api/analyze_active_job"]["get"]["parameters"]
    assert {p["name"] for p in params} == {"printer", "categories"}, [p["name"] for p in params]


def test_the_tool_docstring_says_in_plain_words_what_each_state_means():
    text = " ".join(camera_tool.analyze_active_job.__doc__.split())
    for phrase in ("not an alarm", "percent", "gantry", "surface quality", "base64"):
        assert phrase in text, phrase
    assert "suspect" in text and "failing" in text, "the states are not named"


def test_a_plate_fetch_that_raises_is_None_and_logged_at_warning_by_type():
    with bench() as b, _capturing("bambu_mcp.tools.camera") as lines:
        b.job.gcode_file = "job.3mf"

        def broken(name, file_path, plate_num=None, quality=None):
            raise OSError("a path the log must not show")

        with mock.patch("tools.files.get_plate_thumbnail", broken):
            r = _analyze(b, ["P"])
    assert r["project_thumbnail_png"] is None and r["project_layout_png"] is not None, r
    warnings = [text for level, text in lines if level == "WARNING"]
    assert any("project_thumbnail_png" in t and "OSError" in t for t in warnings), lines
    assert not any("a path the log must not show" in t for t in warnings), warnings


def test_a_detector_settings_error_gives_no_texts_and_is_logged_at_warning():
    with bench() as b, _capturing("bambu_mcp.tools.camera") as lines:
        with mock.patch("tools.detectors.get_detector_settings", lambda name: {"error": "not connected for test"}):
            r = _analyze(b)
    assert r["printer_detectors"] == {}, r
    assert [level for level, _ in lines if level in ("WARNING", "ERROR")] == ["WARNING"], lines


# --- each one-line rule has a test that goes red on it ------------------------------------------


def _miss(mon, reason: str, detail: str = "") -> None:
    """One missed tick in the monitor: the reason and its detail text, as the tick records them."""
    with mon._lock:
        generation = mon._job_generation
    mon._feed(generation, "missed", reason, detail=detail, jpeg=_jpeg(6))


def test_a_port_of_zero_is_a_frame_error_and_the_detector_is_never_called():
    with bench() as b:
        b.port = 0
        r = _analyze(b)
        assert b.detect_calls == 0, b.detect_calls
    assert r["frame_error"] == "the REST server is not running", r
    assert r["frame_score"] is None and r["boxes"] is None, r


def test_the_detector_is_given_the_base_of_the_live_port():
    with bench() as b:
        b.port = 8431
        _analyze(b)
    assert b.frame_bases == ["http://127.0.0.1:8431"], b.frame_bases


def test_telemetry_age_and_layer_stall_are_each_their_own_value():
    now = 5000.0
    with bench() as b, mock.patch.object(job_monitor.time, "monotonic", lambda: now):
        mon = _monitor(b)
        _start_run(b, mon)
        with mon._lock:
            mon._last_update_time = now - 20.0      # telemetry 20 s old
            mon._layer_since = now - 600.0          # on this layer for 10 minutes
            mon._last_gcode_state = "RUNNING"
        r = _analyze(b)
        watch = job_monitor.get_watch(NAME)
    assert (r["telemetry_age_s"], r["layer_stall_minutes"]) == (20.0, 10.0), r
    assert (watch["telemetry_age_s"], watch["layer_stall_minutes"]) == (20.0, 10.0), watch


def test_a_stage_reading_carries_the_stage_text_from_the_watch():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        with mon._lock:
            generation = mon._job_generation
        mon._feed(generation, "idle", "stage", stage="Bed leveling")
        r = _analyze(b)
        watch = job_monitor.get_watch(NAME)
    assert r["reason"] == "stage" and r["stage"] == "Bed leveling" == watch["stage"], r


def test_a_detector_down_reading_carries_its_detail_text_from_the_watch():
    with bench() as b:
        mon = _monitor(b)
        _start_run(b, mon)
        for _ in range(3):  # the watch shows a miss's reason only after MISS_LIMIT misses in a row
            _miss(mon, "detector_down", "the detector did not answer for test")
        r = _analyze(b)
        watch = job_monitor.get_watch(NAME)
    assert r["reason"] == "detector_down", r
    assert r["detail"] == "the detector did not answer for test" == watch["detail"], r


def test_a_job_with_no_file_name_is_never_fetched_for_P():
    with bench() as b:
        b.job.gcode_file = ""
        b.job.project_info = SimpleNamespace(id="Metadata/plate.3mf", plate_num=2)
        r = _analyze(b, ["P"])
        assert b.fetch_args == [], b.fetch_args
    assert r["project_thumbnail_png"] is None and r["project_layout_png"] is None, r


def test_the_plate_number_is_the_project_then_the_job_then_1():
    cases = [
        (SimpleNamespace(id="Metadata/p.3mf", plate_num=3), 2, 3),
        (SimpleNamespace(id="Metadata/p.3mf", plate_num=None), 2, 2),
        (SimpleNamespace(id="Metadata/p.3mf", plate_num=None), None, 1),
    ]
    for project, job_plate, want in cases:
        with bench() as b:
            b.job.gcode_file = "job.3mf"
            b.job.project_info = project
            b.job.plate_num = job_plate
            _analyze(b, ["P"])
            plates = [plate for _, plate in b.fetch_args]
        assert plates == [want, want], (want, plates)


def test_the_file_path_is_the_project_id_then_the_gcode_file():
    with bench() as b:
        b.job.gcode_file = "beta.3mf"
        b.job.project_info = SimpleNamespace(id="Metadata/alpha.3mf", plate_num=1)
        _analyze(b, ["P"])
        paths = {path for path, _ in b.fetch_args}
    assert paths == {"Metadata/alpha.3mf"}, paths
    with bench() as b:
        b.job.gcode_file = "beta.3mf"
        b.job.project_info = SimpleNamespace(id="   ", plate_num=1)
        _analyze(b, ["P"])
        paths = {path for path, _ in b.fetch_args}
    assert paths == {"beta.3mf"}, paths


def test_a_job_file_that_is_not_a_3mf_is_never_fetched_for_P():
    with bench() as b:
        b.job.gcode_file = "job.gcode"
        r = _analyze(b, ["P"])
        assert b.fetch_args == [], b.fetch_args
    assert r["project_thumbnail_png"] is None and r["project_layout_png"] is None, r


def test_open_job_state_urls_come_from_generated_url():
    with bench() as b, mock.patch.object(public_url, "generated_url", lambda path: f"generated:{path}"):
        mon = _monitor(b)
        _start_run(b, mon)
        _judge(mon, [Box(0.7, *ON_BED, 10, 10)])
        r = _open(b)
        Path(r["paths"][0]).unlink()
    assert r["urls"] == [f"generated:{r['paths'][0]}"], r


def test_the_link_of_open_job_state_opens_the_picture_it_names():
    for name in (NAME, "my printer #1 100%"):
        with bench() as b:
            mon = _monitor(b, name)
            _start_run(b, mon)
            _judge(mon, [Box(0.7, *ON_BED, 10, 10)])
            r = _open(b, name, desktop="0")
            job_monitor._monitors.pop(name, None)
            link = urllib.parse.urlsplit(r["urls"][0])
            resp = _APP.test_client().get(f"{link.path}?{link.query}")
            want = Path(r["paths"][0]).read_bytes()
            Path(r["paths"][0]).unlink()
        assert (resp.status_code, resp.mimetype) == (200, "image/jpeg") and resp.data == want, (name, resp.status_code)


def _route(b, query: str):
    with mock.patch.object(api_server, "_get_printer", lambda args=None: (b.printer, NAME)):
        return _APP.test_client().get(f"/api/analyze_active_job?printer={NAME}&{query}")


def test_every_tool_error_is_a_400_through_the_route():
    with bench() as b:
        resp = _route(b, "categories=Z")
        assert resp.status_code == 400, resp.status_code
        assert json.loads(resp.data) == {"error": "invalid_category", "detail": "use X, C or P"}
        b.protocol = "none"
        resp = _route(b, "categories=X")
        assert resp.status_code == 400 and json.loads(resp.data)["error"] == "no_camera", resp.status_code
        b.protocol = "tcp_tls"
        b.capture_raises = ConnectionError("no frame for test")
        resp = _route(b, "categories=X")
        assert resp.status_code == 400, resp.status_code
        assert json.loads(resp.data) == {"error": "stream_failed", "detail": "no frame for test"}
        b.capture_raises = None
        b.no_printer = True
        resp = _route(b, "categories=X")
        assert resp.status_code == 400, resp.status_code
        assert json.loads(resp.data) == {"error": f"Printer '{NAME}' not connected"}


def test_the_route_trims_spaces_and_empty_parts_from_categories():
    with bench() as b:
        resp = _route(b, "categories=%20X%20,%20,c%20")
        body = json.loads(resp.data)
    assert resp.status_code == 200, body
    assert "picture_jpg" in body and "raw_jpg" in body and "project_thumbnail_png" not in body, sorted(body)


def test_detector_texts_show_off_or_on_with_each_sensitivity_level_and_skip_the_unsupported():
    settings = {
        "spaghetti_detector": {"enabled": True, "sensitivity": "low", "supported": True},
        "airprinting_detector": {"enabled": True, "sensitivity": "medium", "supported": True},
        "purgechutepileup_detector": {"enabled": True, "sensitivity": "high", "supported": True},
        "nozzleclumping_detector": {"enabled": False, "sensitivity": "high", "supported": True},
        "buildplate_marker_detector": {"enabled": True, "supported": True},
        "nozzle_blob_detect": {"enabled": True, "supported": False},
    }
    with mock.patch("tools.detectors.get_detector_settings", lambda name: settings):
        texts = _detector_texts(NAME)
    assert texts == {"spaghetti_detector": "on, low", "airprinting_detector": "on, medium",
                     "purgechutepileup_detector": "on, high", "nozzleclumping_detector": "off",
                     "buildplate_marker_detector": "on"}, texts


def test_detector_texts_is_None_for_a_printer_not_connected():
    with mock.patch("tools.detectors.get_detector_settings", lambda name: {"error": "not connected"}):
        assert _detector_texts(NAME) is None


def test_the_no_result_text_says_a_paused_print_is_not_judged():
    with bench() as b:
        b.state.gcode_state = "PAUSE"
        r = camera_tool.open_job_state(NAME)
    assert r["error"] == "no_result", r
    assert "RUNNING" in r["detail"] and "PAUSE" not in r["detail"], r["detail"]


# --- the picture file: the shared name cut, no link followed, the two errors ---------------------


def _ready(b, name: str):
    mon = _monitor(b, name)
    _start_run(b, mon)
    _judge(mon, [Box(0.7, *ON_BED, 10, 10)])
    return mon


def test_a_symlink_at_the_picture_path_is_refused_and_its_target_is_not_written():
    name = "symlink-probe"
    link = Path("/tmp") / f"bambu_job_state_{name}.jpg"
    with tempfile.TemporaryDirectory(prefix="jobstate-") as d, bench() as b:
        victim = Path(d) / "victim.jpg"
        victim.write_bytes(b"untouched")
        _ready(b, name)
        link.unlink(missing_ok=True)
        link.symlink_to(victim)
        try:
            r = _open(b, name=name)
        finally:
            link.unlink(missing_ok=True)
            job_monitor._monitors.pop(name, None)
        assert victim.read_bytes() == b"untouched", "the symbolic link's target was written"
    assert r["error"] == "unsafe_output_path" and r["detail"], r
    b.popen.assert_not_called()


def test_the_private_write_refuses_a_symlink_it_is_handed_and_logs_at_warning():
    link = Path("/tmp") / "bambu_write_probe_link.jpg"
    with tempfile.TemporaryDirectory(prefix="writeprobe-") as d:
        victim = Path(d) / "victim.jpg"
        victim.write_bytes(b"untouched")
        link.unlink(missing_ok=True)
        link.symlink_to(victim)
        try:
            with _capturing("bambu_mcp.tools.charts") as lines:
                r = charts._write_private(link, b"new", "the probe file")
        finally:
            link.unlink(missing_ok=True)
        assert victim.read_bytes() == b"untouched", "the symbolic link's target was written"
    assert r["error"] == "unsafe_output_path" and "symbolic link" in r["detail"], r
    assert [level for level, _ in lines] == ["WARNING"], lines


def test_a_directory_at_the_picture_path_is_write_failed_and_logged_at_warning_by_type():
    name = "dir-probe"
    path = Path("/tmp") / f"bambu_job_state_{name}.jpg"
    path.mkdir(exist_ok=True)
    try:
        with bench() as b:
            _ready(b, name)
            with _capturing("bambu_mcp.tools.charts") as lines:
                r = _open(b, name=name)
            job_monitor._monitors.pop(name, None)
    finally:
        path.rmdir()
    assert r["error"] == "write_failed" and r["detail"], r
    warnings = [text for level, text in lines if level == "WARNING"]
    assert len(warnings) == 1 and "IsADirectoryError" in warnings[0], lines


def test_a_full_disk_is_write_failed_and_logged_at_warning_and_does_not_raise():
    name = "full-disk-probe"
    with bench() as b:
        _ready(b, name)
        with _capturing("bambu_mcp.tools.charts") as lines, \
                mock.patch.object(charts.os, "open", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            r = _open(b, name=name)
        job_monitor._monitors.pop(name, None)
    assert r == {"error": "write_failed", "detail": "[Errno 28] No space left on device"}, r
    warnings = [text for level, text in lines if level == "WARNING"]
    assert len(warnings) == 1 and "OSError" in warnings[0], lines


def test_a_path_that_cannot_be_resolved_is_unsafe_and_logged_at_warning():
    name = "resolve-probe"
    with bench() as b:
        _ready(b, name)
        with _capturing("bambu_mcp.tools.charts") as lines, \
                mock.patch.object(Path, "resolve", side_effect=RuntimeError("loop for test")):
            r = _open(b, name=name)
        job_monitor._monitors.pop(name, None)
    assert r["error"] == "unsafe_output_path", r
    assert [level for level, _ in lines] == ["WARNING"], lines


def test_an_over_long_printer_name_is_cut_with_a_digest_and_written_not_raised():
    picture = _jpeg(7)
    long_a, long_b = "p" * 230 + "A", "p" * 230 + "B"
    with bench() as b, mock.patch.object(job_monitor, "get_watch_picture", lambda name: picture), \
            mock.patch.object(job_monitor, "get_watch", lambda name: {
                "state": "clear", "reason": "", "lift": 0.0, "last": None}):
        ra = _open(b, name=long_a)
        rb = _open(b, name=long_b)
        files = [Path(r["paths"][0]) for r in (ra, rb) if "paths" in r]
        contents = [f.read_bytes() for f in files]
        for f in files:
            f.unlink(missing_ok=True)
    assert "error" not in ra and "error" not in rb, (ra, rb)
    assert all(len(f.name.encode()) <= 200 for f in files), [f.name for f in files]
    assert files[0] != files[1], "two long names sharing a head got one file"
    assert contents == [picture, picture]


def test_the_picture_file_is_created_readable_by_its_owner_only():
    name = "mode-probe"
    with bench() as b:
        _ready(b, name)
        r = _open(b, name=name)
        path = Path(r["paths"][0])
        mode = path.stat().st_mode & 0o777
        path.unlink()
        job_monitor._monitors.pop(name, None)
    assert "error" not in r, r
    assert mode == 0o600, oct(mode)


def test_the_timestamp_is_when_the_picture_was_taken_not_when_the_detector_answered():
    taken = datetime.datetime(2027, 1, 2, 12, 0, 0, tzinfo=datetime.timezone.utc)
    now = [taken]

    class Clock:
        @staticmethod
        def now(tz=None):
            return now[0]

    def slow_detector(jpeg, frame_base):
        now[0] = taken + datetime.timedelta(seconds=30)  # the detector takes 30 s to answer
        return []

    with bench() as b, mock.patch.object(camera_tool, "datetime", Clock), \
            mock.patch.object(detector, "detect", slow_detector):
        r = _analyze(b)
    assert r["timestamp"] == taken.isoformat(), r["timestamp"]


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
