"""Regression tests for the camera and charts defects in bambu-mcp.

Stage gate. The background monitor read ``getattr(state, "stage", 255)``, an attribute BambuState
does not have, so the stage was always 255 and the gate that holds camera work back during heating,
leveling, filament changes and pauses never held anything back. The stage lives on the job record,
``ActiveJobInfo.stage_id`` (bpm copies the printer's ``stg_cur`` into it), and the watch reads that.

Same defect class, fixed here: a name that does not exist read through ``getattr(x, name, default)``
or an ``import`` inside a ``try`` that swallows the failure. ``from bambu_printer_manager import
getPrinterSeriesByModel`` (the package is ``bpm``) left ``printer_series`` at "UNKNOWN" for every
printer, and ``nozzle_flow_type`` read ``flow_type`` where the nozzle record calls it ``flow``. The
charts AMS panel imported ``get_spool_info`` from ``tools.filament``; it lives in ``tools.state``.

The tests drive the real monitor, tools and charts with real bpm objects (BambuState,
ActiveJobInfo, BambuSpool, NozzleCharacteristics). Only the camera frame source, session_manager and
the OS viewer launch are stubbed. Nothing here touches a printer, the network or the daemon.

Stage text, HUD and URLs (added with the review fixes). resume_print's docstring numbered the pause
stages with the deleted off-by-one table (user pause 17, M400 pause 6, filament runout 7); bpm's
parseStage says 16, 5 and 6. The stream HUD read ``e.description`` from HMS entries, which carry the
text under ``msg`` (so every tooltip was blank), and hid the stage row only for a stage name that
the deleted table used ("Printing normally"), so it showed "Printing" and "Completed" as if they were
activities. open_charts and view_stream interpolated the printer name, resolution and quality into
URLs without escaping, so a name containing "&", "#", "+" or a space reached the server truncated or
altered, and view_stream never checked the resolution. The HUD tests run the real served script under
node against a stub DOM (skipped with a printed SKIP line when node is not installed).

Active HMS and job reset (second pass). The camera status sends only the active HMS faults, by the one
rule tools.state._active_hms applies (the first device_hms, beside a device_error). A picture judged for
a job that a reset has since replaced is dropped.

Run directly (no pytest needed):  .venv/bin/python3 test_camera_defects.py
"""

import ast
import contextlib
import http.client
import http.server
import importlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import session_manager as sm_mod  # noqa: E402
from bpm.bambuproject import ActiveJobInfo  # noqa: E402
from bpm.bambuspool import BambuSpool  # noqa: E402
from bpm.bambustate import BambuState  # noqa: E402
from bpm.bambutools import PrinterModel, parseStage  # noqa: E402
import api_server  # noqa: E402
import public_url  # noqa: E402
from camera import detector, failure_view, job_monitor, mjpeg_server, protocol  # noqa: E402
from tools import camera as camera_tool  # noqa: E402
from tools import charts as charts_tool  # noqa: E402
from tools import notifications as notifications_tool  # noqa: E402
from tools import print_control as print_control_tool  # noqa: E402
from tools import state as state_mod  # noqa: E402

REPO = Path(__file__).resolve().parent

# Stage codes that mean no activity is in progress: bpm's parseStage gives -1 and 0 an empty name,
# 100 "Printing" and 255 "Completed". While a job is RUNNING or PAUSE these are a normal print.
QUIET = (-1, 0, 100, 255)


def _jpeg(w=160, h=90, top=255):
    """Noise frame. A low ``top`` keeps the 10 s hot-pixel pre-check below its trigger, so a tick
    runs the full analysis only when the analysis interval says so."""
    rng = np.random.default_rng(7)
    buf = io.BytesIO()
    Image.fromarray(rng.integers(0, top, (h, w, 3), dtype=np.uint8)).save(buf, format="JPEG")
    return buf.getvalue()


class _Manager:
    def __init__(self, state, job, printer):
        self.state, self.job, self.printer = state, job, printer

    def get_state(self, name):
        return self.state

    def get_job(self, name):
        return self.job

    def get_config(self, name):
        return None

    def get_printer(self, name):
        return self.printer


def _printer(model=PrinterModel.H2D):
    cfg = SimpleNamespace(hostname="printer.invalid", printer_model=model, capabilities=None,
                          bpm_cache_path=None, serial_number=None)
    return SimpleNamespace(config=cfg, speed_level=0, light_state=False)


def _job(stage_id, **kw):
    return ActiveJobInfo(stage_id=stage_id, stage_name=parseStage(stage_id), **kw)


@contextlib.contextmanager
def _env(state, job, printer=None, jpeg=None):
    """Swap in a session manager holding real bpm objects and a frame source. Yields the list that
    records every frame capture, so a test can tell whether camera work ran."""
    tmp = Path(tempfile.mkdtemp(prefix="camdefects-"))
    captures = []

    def _capture(*a, **k):
        captures.append(1)
        return jpeg

    mgr = _Manager(state, job, printer or _printer())
    saved = (sm_mod.session_manager, camera_tool.session_manager, state_mod.session_manager,
             job_monitor._PERSIST_DIR, job_monitor._capture_one_frame, camera_tool._capture_jpeg,
             camera_tool.get_protocol, camera_tool._get_printer_checked)
    sm_mod.session_manager = camera_tool.session_manager = state_mod.session_manager = mgr
    job_monitor._PERSIST_DIR = tmp
    job_monitor._capture_one_frame = _capture
    camera_tool._capture_jpeg = _capture
    camera_tool.get_protocol = lambda printer: "tcp_tls"
    camera_tool._get_printer_checked = lambda name: (mgr.printer, None)
    try:
        yield captures
    finally:
        (sm_mod.session_manager, camera_tool.session_manager, state_mod.session_manager,
         job_monitor._PERSIST_DIR, job_monitor._capture_one_frame, camera_tool._capture_jpeg,
         camera_tool.get_protocol, camera_tool._get_printer_checked) = saved
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def _watch_env(state, job, printer=None, jpeg=None):
    """_env with the detector, the protocol and the REST port answering, so one failure-watch tick can judge.
    Yields the list of frame captures, as _env does."""
    saved = (detector.configured, detector.detect, protocol.get_protocol, api_server.get_port, public_url.base)
    detector.configured = lambda: True
    detector.detect = lambda frame, base: []
    protocol.get_protocol = lambda printer: "tcp_tls"
    api_server.get_port = lambda: 8080
    public_url.base = lambda port: "http://127.0.0.1:8080"
    try:
        with _env(state, job, printer=printer, jpeg=jpeg) as captures:
            yield captures
    finally:
        detector.configured, detector.detect, protocol.get_protocol, api_server.get_port, public_url.base = saved


def _watch_tick(stage_id, gcode_state="RUNNING", jpeg=None, name="camdef-tick"):
    """One failure-watch tick against a named job at ``stage_id``. Returns the watch's view and the frames captured."""
    state = BambuState(gcode_state=gcode_state)
    with _watch_env(state, _job(stage_id, subtask_name="camdef-job"), jpeg=jpeg or _jpeg()) as captures:
        mon = job_monitor._PrinterMonitor(name)
        mon._watch_tick()
        return mon.watch_view(), len(captures)


# --------------------------------------------------------------------------- defect 2: stage gate

def _bpm_gated_codes():
    named = {c for c in range(-1, 256) if not parseStage(c).startswith("Stage [")}
    return sorted(named - set(QUIET))


def test_gate_holds_back_camera_work_in_every_named_activity_stage():
    # One tick per stage code bpm names as an activity (bed leveling, preheat, filament change, pause,
    # calibration, ...). The expected set is read from bpm's own table, so a code bpm adds later fails
    # here instead of being silently judged or silently gated.
    gated = _bpm_gated_codes()
    assert len(gated) >= 60, len(gated)
    failures = []
    for code in gated:
        view, captures = _watch_tick(code)
        if not (captures == 0 and view["reason"] == "stage" and view["stage"] == parseStage(code)):
            failures.append((code, captures, view["reason"]))
    assert not failures, f"{len(failures)} of {len(gated)} stages not gated, e.g. {failures[:3]}"


def test_normal_print_is_not_gated():
    # The control for the gate: quiet codes and codes bpm does not name must still reach the camera.
    # Without this a gate keyed on the wrong value would hold the watch back for the whole print.
    for code in QUIET + (59, 60, 150, 200):
        view, captures = _watch_tick(code)
        assert captures > 0, f"stage {code}: camera work was held back"
        assert view["reason"] != "stage", f"stage {code}: gated {view}"


def test_a_stage_does_not_hold_back_the_first_picture_after_it():
    # Leveling for 30 s, then the print starts: the first picture after the stage is judged on that tick,
    # not a tick later.
    state = BambuState(gcode_state="RUNNING")
    job = _job(1, subtask_name="camdef-job")
    with _watch_env(state, job, jpeg=_jpeg()) as captures:
        mon = job_monitor._PrinterMonitor("camdef-resume")
        mon._watch_tick()
        assert mon.watch_view()["reason"] == "stage" and not captures, mon.watch_view()
        job.stage_id, job.stage_name = 0, parseStage(0)
        mon._watch_tick()
        assert mon.watch_view()["judged"] == 1, mon.watch_view()


def test_gated_picture_reports_the_activity_stage():
    for code in (1, 5, 7, 16, 22):
        view, _ = _watch_tick(code)
        assert (view["reason"], view["stage"]) == ("stage", parseStage(code)), view


def test_a_new_job_starts_from_clean_state():
    # The watch's per-job state (the judged count, the run history and the frame score) starts over at a
    # job start, and the last judged picture is kept only as the previous job's, marked past.
    state = BambuState(gcode_state="RUNNING")
    with _watch_env(state, _job(0, subtask_name="camdef-job"), jpeg=_jpeg()):
        mon = job_monitor._PrinterMonitor("camdef-newjob")
        mon._watch_tick()
        assert mon.watch_view()["judged"] == 1 and mon.watch_history(), "no picture judged"
        mon._last_gcode_state = "FINISH"
        mon.on_update()  # FINISH -> RUNNING
        view = mon.watch_view()
        assert view["judged"] == 0 and view["frame_score"] is None, view
        assert view["last"]["past"] is True, view
        assert mon.watch_history() == [], "previous job's history survived the job start"


def test_yolo_is_gone_and_nothing_needs_onnxruntime():
    """The YOLO layer never ran: its model URL returned 404, so yolo_available was always False.
    It is removed together with the onnxruntime dependency it alone needed."""
    import importlib.util

    here = Path(__file__).resolve().parent
    assert importlib.util.find_spec("camera.yolo_detector") is None
    assert "yolo" not in (here / "camera" / "job_monitor.py").read_text().lower()
    assert "onnxruntime" not in (here / "pyproject.toml").read_text().lower()


def test_is_stage_gated_answers_every_code_from_minus_1_to_260_as_before():
    activity = set(range(1, 59)) | set(range(70, 78)) | set(range(245, 248))
    got = {c for c in range(-1, 261) if failure_view.is_stage_gated(c)}
    assert got == activity, sorted(got ^ activity)
    assert failure_view.is_stage_gated(None) is False and failure_view.is_stage_gated("x") is False


# --------------------------------------------------------------------------- defect 4: bad lookups

def _module_imports(path):
    tree = ast.parse(path.read_text())
    return [(node.lineno, node.col_offset, node.module, [a.name for a in node.names])
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module]


def test_every_import_in_charts_and_camera_resolves():
    # ast.walk reaches imports inside function bodies, which is where these live.
    checked = nested = 0
    unresolved = []
    for rel in ("tools/charts.py", "tools/camera.py"):
        for lineno, col, module, names in _module_imports(REPO / rel):
            checked += 1
            nested += col > 0
            try:
                mod = importlib.import_module(module)
            except ImportError as exc:
                unresolved.append(f"{rel}:{lineno} from {module}: {exc}")
                continue
            for name in names:
                if name == "*" or hasattr(mod, name):
                    continue
                try:
                    importlib.import_module(f"{module}.{name}")
                except ImportError:
                    unresolved.append(f"{rel}:{lineno} from {module} import {name}")
    assert checked >= 20 and nested >= 5, (checked, nested)  # the scan is not vacuous
    assert not unresolved, unresolved


def _spool(slot, ams_id, type_, color, remaining):
    return BambuSpool(id=4 * ams_id + slot, slot_id=slot, ams_id=ams_id, type=type_, color=color,
                      remaining_percent=remaining)


def _ams_svg(spools):
    state = BambuState(spools=spools)
    with _env(state, None):
        return charts_tool._row_ams("camdef-ams")


def _ams_bar_widths(spools):
    """Bar lengths as drawn: the figure is inspected on its way into the SVG renderer."""
    seen = []
    real = charts_tool._svg

    def _spy(fig):
        seen.extend(p.get_width() for p in fig.axes[0].patches)
        return real(fig)

    charts_tool._svg = _spy
    try:
        _ams_svg(spools)
    finally:
        charts_tool._svg = real
    return seen


def test_ams_panel_lists_the_real_spools():
    svg = _ams_svg([_spool(0, 0, "PLA", "#00FF00FF", 80), _spool(1, 0, "PETG", "#0000FFFF", 35)])
    assert "No AMS spool data" not in svg, "panel fell back to the placeholder"
    assert "<!-- 80% -->" in svg and "<!-- 35% -->" in svg, "remaining percentages not drawn"
    assert "#00ff00" in svg and "#0000ff" in svg, "spool colours not drawn"


def test_ams_panel_colours_a_spool_whose_colour_is_a_css_name():
    # get_spool_info reports a colour as a CSS3 name when the RGB matches one exactly.
    svg = _ams_svg([_spool(0, 0, "PLA", "red", 50)])
    assert "<!-- 50% -->" in svg and "#ff0000" in svg, "named colour fell back to grey"
    assert "#454545" not in svg


def test_ams_panel_skips_empty_slots_and_marks_unknown_remaining():
    spools = [_spool(0, 0, "PLA", "#FF0000FF", -1),                 # remain unreported
              _spool(1, 0, "", "00000000", 0),                       # empty slot
              BambuSpool(id=254, slot_id=254, ams_id=-1, type="", color="00000000",
                         remaining_percent=-1)]                      # empty external holder
    svg = _ams_svg(spools)
    assert "No AMS spool data" not in svg, "panel fell back to the placeholder"
    assert "<!-- n/a -->" in svg and "<!-- -1% -->" not in svg, "unknown remaining not marked"
    assert svg.count("<!-- 0% -->") == 0, "an empty slot was drawn as a spool"


def test_ams_panel_never_draws_a_negative_bar():
    # remaining_percent is -1 when the tray reports no 'remain' value.
    widths = _ams_bar_widths([_spool(0, 0, "PLA", "#FF0000FF", -1), _spool(1, 0, "PETG", "#0000FFFF", 50)])
    assert widths == [0.0, 50.0], widths


def test_ams_panel_with_only_empty_slots_shows_the_placeholder():
    svg = _ams_svg([_spool(0, 0, "", "00000000", 0)])
    assert "No AMS spool data" in svg


# ------------------------------------------ same class: a wrong name read through a silent default

# --------------------------------------------------------------------------- defect 7: null score

def test_open_job_state_reports_the_watch_and_its_last_judged_frame_score():
    # Turned from the anomaly-score test: open_job_state now shows the failure watch's last judged picture.
    name = "camdef-open"
    state = BambuState(gcode_state="RUNNING")
    with _env(state, _job(0, subtask_name="job-1"), jpeg=_jpeg()):
        mon = job_monitor._PrinterMonitor(name)
        job_monitor._monitors[name] = mon
        try:
            with mon._lock:
                generation = mon._job_generation
            mon._feed(generation, "judged", 0.6, jpeg=_jpeg(), boxes=[], size=(160, 90))
            judged = job_monitor.get_watch(name)
            with mock.patch("subprocess.Popen"):
                r = camera_tool.open_job_state(name)
        finally:
            job_monitor._monitors.pop(name, None)
            Path(f"/tmp/bambu_job_state_{name}.jpg").unlink(missing_ok=True)
    assert "error" not in r, r
    assert (r["state"], r["reason"], r["lift"]) == (judged["state"], judged["reason"], judged["lift"]), r
    assert r["frame_score"] == 0.6 and r["past"] is False and r["job_name"] == "job-1", r


# --------------------------------------------------------------------------- stage text (resume_print)

def _stage_code(name):
    codes = [c for c in range(-1, 256) if parseStage(c) == name]
    assert len(codes) == 1, (name, codes)
    return codes[0]


_STAGE_PHRASES = {"user": "Paused by user", "M400": "M400 pause", "runout": "Filament runout pause"}


def _stage_claims(doc):
    """Every ``stg_cur=N`` in ``doc`` paired with the stage phrase closest before it. A number with
    no recognisable phrase ahead of it is returned under None so the caller fails on it."""
    text = " ".join(doc.split())
    claims = []
    for m in re.finditer(r"stg_cur=(\d+)", text):
        ctx = text[max(0, m.start() - 45):m.start()].lower()
        key = max(_STAGE_PHRASES, key=lambda k: ctx.rfind(k.lower()))
        claims.append((key if key.lower() in ctx else None, int(m.group(1))))
    return claims


def test_resume_print_stage_codes_are_the_ones_parseStage_names():
    claims = _stage_claims(print_control_tool.resume_print.__doc__)
    assert claims, "resume_print documents no stg_cur codes"
    wrong = [(key, n) for key, n in claims
             if key is None or parseStage(n) != _STAGE_PHRASES[key]]
    assert not wrong, (
        f"resume_print numbers pause stages differently from bpm parseStage: {wrong}; "
        f"parseStage says {[(k, _stage_code(v)) for k, v in _STAGE_PHRASES.items()]}")
    assert {k for k, _ in claims} == set(_STAGE_PHRASES), claims


def test_no_tool_docstring_in_print_control_or_notifications_carries_a_wrong_stage_number():
    bad = []
    for mod in (print_control_tool, notifications_tool):
        for name, fn in vars(mod).items():
            doc = getattr(fn, "__doc__", None) if callable(fn) else None
            if not doc or getattr(fn, "__module__", None) != mod.__name__:
                continue
            for key, n in _stage_claims(doc):
                if key is None or parseStage(n) != _STAGE_PHRASES[key]:
                    bad.append((mod.__name__, name, key, n))
    assert not bad, bad


def test_resume_print_points_at_a_stage_table_that_exists():
    doc = print_control_tool.resume_print.__doc__
    assert "get_job_info" in doc, "resume_print no longer says where the full stage table lives"
    table = state_mod.get_job_info.__doc__
    for code in (_stage_code(v) for v in _STAGE_PHRASES.values()):
        assert f"{code}={parseStage(code)}" in table, (code, parseStage(code))


# --------------------------------------------------------------------------- stream HUD (mjpeg_server)

_HUD_HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const els = {};
function noop() { return undefined; }
function deep() {   // canvas context: any property is callable and returns another stub
  return new Proxy(function () {}, { get: (t, p) => p === 'then' ? undefined : deep(),
                                     apply: () => deep(), set: () => true });
}
function makeEl(id) {
  const classes = new Set(['hidden']);
  const store = { id, textContent: '', innerHTML: '', className: '', style: {}, children: [] };
  store.classList = { add: c => classes.add(c), remove: c => classes.delete(c),
                      contains: c => classes.has(c), toggle: c => classes.has(c) ? classes.delete(c) : classes.add(c) };
  store._classes = classes;
  store.getContext = () => deep();
  return new Proxy(store, { get(t, p) { return p in t ? t[p] : (p === 'then' ? undefined : noop); },
                            set(t, p, v) { t[p] = v; return true; } });
}
const document = {
  getElementById: id => els[id] || (els[id] = makeEl(id)),
  querySelector: () => makeEl('q'), querySelectorAll: () => [], createElement: () => makeEl('c'),
  addEventListener: noop, body: makeEl('body'), documentElement: makeEl('html'),
};
const ctx = vm.createContext({
  document, window: { open: noop, addEventListener: noop, innerWidth: 800, innerHeight: 600 },
  fetch: () => new Promise(() => {}), setInterval: noop, setTimeout: noop, clearTimeout: noop,
  clearInterval: noop, requestAnimationFrame: noop,
  localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
  location: { search: '', origin: 'http://x' }, console, Date, Math, JSON, parseInt, parseFloat, isNaN,
  URLSearchParams, AbortController, TextDecoder, Uint8Array, Promise, navigator: { userAgent: 'test' },
  Image: function () {}, performance: { now: () => 0 },
});
vm.runInContext(script, ctx);
const out = [];
for (const c of cases) {
  for (const k of Object.keys(els)) delete els[k];
  vm.runInContext(c.fn + '(' + JSON.stringify(c.arg) + ')', ctx);
  const snap = {};
  for (const id of c.watch) {
    const e = document.getElementById(id);
    snap[id] = { text: e.textContent, html: e.innerHTML, hidden: e._classes.has('hidden') };
  }
  out.push(snap);
}
console.log(JSON.stringify(out));
"""


def _hud_script():
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", mjpeg_server._HTML_PAGE, re.S)
    assert len(scripts) == 1, len(scripts)
    return scripts[0]


def _run_hud(cases):
    """Run the real served HUD script under node with a stub DOM; call ``fn(arg)`` per case and return
    the watched elements' text, innerHTML and hidden-class state. None when node is not installed."""
    node = shutil.which("node")
    if node is None:
        return None
    tmp = Path(tempfile.mkdtemp(prefix="hud-"))
    try:
        (tmp / "hud.js").write_text(_hud_script(), encoding="utf-8")
        (tmp / "harness.js").write_text(_HUD_HARNESS, encoding="utf-8")
        proc = subprocess.run([node, str(tmp / "harness.js"), str(tmp / "hud.js")],
                              input=json.dumps(cases), capture_output=True, text=True, timeout=60)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert proc.returncode == 0, proc.stderr[-800:]
    return json.loads(proc.stdout)


def _skip_without_node(name):
    if shutil.which("node") is None:
        print(f"SKIP {name}: node is not installed, the HUD script was not executed")
        return True
    return False


def _status(stage_name, hms=None):
    return {"fn": "update", "watch": ["stage-row", "errors"],
            "arg": {"gcode_state": "RUNNING", "stage_name": stage_name, "hms_errors": hms or []}}


def test_hud_hms_tooltip_reads_the_msg_field_in_both_branches_text():
    # bpm HMS entries (and tools.camera._build_status, which feeds /status) carry {code, msg, url}.
    js = _hud_script()
    assert js.count("""title="'+escAttr(e.msg)+'\"""") == 2, js.count("e.msg")
    assert "e.description" not in js


def test_hud_hms_tooltip_shows_the_message_for_linked_and_unlinked_entries():
    if _skip_without_node("test_hud_hms_tooltip_shows_the_message_for_linked_and_unlinked_entries"):
        return
    hms = [{"code": "0700_1", "msg": "AMS filament may be tangled", "url": "http://wiki.invalid/x"},
           {"code": "0300_2", "msg": "Nozzle temperature abnormal", "url": ""}]
    (snap,) = _run_hud([_status("", hms)])
    html = snap["errors"]["html"]
    assert 'title="AMS filament may be tangled"' in html, html
    assert 'title="Nozzle temperature abnormal"' in html, html
    assert not snap["errors"]["hidden"], snap


def _catalogue_message_with_a_double_quote():
    from bpm.bambutools import HMS_STATUS
    for kind in ("device_error", "device_hms"):
        for entry in HMS_STATUS["data"][kind]["en"]:
            if '"' in (entry.get("intro") or ""):
                return entry["intro"]
    raise AssertionError("bpm's HMS catalogue has no message containing a double quote")


def test_hud_hms_tooltip_survives_catalogue_text_with_quotes_and_markup():
    # 135 of bpm's 6204 HMS messages contain a double quote ('please select "Resume" to retry'), which
    # would close an unescaped title="..." attribute at the first quote.
    if _skip_without_node("test_hud_hms_tooltip_survives_catalogue_text_with_quotes_and_markup"):
        return
    real = _catalogue_message_with_a_double_quote()
    hard = 'a "quoted" <b>&</b> word'
    hms = [{"code": "C1", "msg": real, "url": "http://wiki.invalid/x"}, {"code": "C2", "msg": hard, "url": ""}]
    (snap,) = _run_hud([_status("", hms)])
    html = snap["errors"]["html"]
    esc = lambda t: t.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    assert f'title="{esc(real)}"' in html, html
    assert f'title="{esc(hard)}"' in html, html
    assert html.count("<a ") == 1 and html.count("<span ") == 1 and "<b>" not in html, html


def test_hud_stage_row_literals_are_bpms_names_text():
    js = _hud_script()
    assert f"sn!=='{parseStage(100)}'&&sn!=='{parseStage(255)}'" in js, "stage row is not keyed on bpm's names"
    assert "Printing normally" not in js


def test_hud_stage_row_hides_for_no_stage_printing_and_completed_and_shows_every_activity():
    if _skip_without_node("test_hud_stage_row_hides_for_no_stage_printing_and_completed_and_shows_every_activity"):
        return
    names = sorted({parseStage(c) for c in range(-1, 256)})
    snaps = _run_hud([_status(n) for n in names])
    quiet = {parseStage(c) for c in QUIET}
    assert quiet == {"", "Printing", "Completed"}, quiet
    wrong_shown = [n for n, s in zip(names, snaps) if n in quiet and not s["stage-row"]["hidden"]]
    wrong_hidden = [n for n, s in zip(names, snaps)
                    if n not in quiet and not n.startswith("Stage [") and s["stage-row"]["hidden"]]
    assert not wrong_shown, f"stage row shown for a stage that is not an activity: {wrong_shown}"
    assert not wrong_hidden, f"stage row hidden for an activity: {wrong_hidden}"
    assert len(names) > 60, len(names)


# --------------------------------------------------------------------------- URL builders

_AWKWARD = "Bay A&B #1+x y%z"        # "&", "#", "+", a space and a literal "%"; no "/" (a path here)
_STREAM = {"url": "http://localhost:1234/", "port": 1234, "protocol": "tcp_tls"}


@contextlib.contextmanager
def _view_stream_env():
    """Stub the server start, the tab lookup and the browser launch; yield (opened_urls, start_calls)."""
    opened, starts = [], []

    def _start(n):
        starts.append(n)
        return dict(_STREAM)

    with mock.patch.object(camera_tool, "start_stream", _start), \
            mock.patch.object(camera_tool, "_focus_existing_tab", lambda u: False), \
            mock.patch("webbrowser.open", lambda u: opened.append(u) or True):
        yield opened, starts


def _query(url):
    parts = urllib.parse.urlsplit(url)
    return parts, urllib.parse.parse_qs(parts.query, keep_blank_values=True)


def test_view_stream_urls_for_an_ordinary_name_are_unchanged():
    with _view_stream_env() as (opened, _):
        default = camera_tool.view_stream("h2d")
        dotted = camera_tool.view_stream("h2d-1.a_b~c")
    assert default["url"] == "http://localhost:1234/", default
    assert opened[0] == "http://localhost:1234/open?name=bambu-h2d", opened
    assert dotted["url"] == "http://localhost:1234/", dotted
    assert opened[1] == "http://localhost:1234/open?name=bambu-h2d-1.a_b~c", opened


def test_view_stream_portal_url_round_trips_an_awkward_printer_name():
    with _view_stream_env() as (opened, _):
        camera_tool.view_stream(_AWKWARD)
    parts, q = _query(opened[0])
    assert parts.path == "/open" and parts.fragment == "", opened[0]
    assert q == {"name": [f"bambu-{_AWKWARD}"]}, (opened[0], q)


def test_view_stream_takes_no_resolution_or_quality():
    # The page plays the camera's own video; nothing can resize passthrough H.264 per tab.
    import inspect
    assert list(inspect.signature(camera_tool.view_stream).parameters) == ["name"]


@contextlib.contextmanager
def _open_charts_env(api_port):
    opened = []
    with mock.patch.object(charts_tool, "render_charts_html", lambda n: "<html>charts</html>"), \
            mock.patch("tools.system.get_server_info", lambda: {"api_port": api_port}), \
            mock.patch("tools.camera._focus_existing_tab", lambda u: False), \
            mock.patch("webbrowser.open", lambda u: opened.append(u) or True):
        yield opened


def _open_charts(name, api_port):
    out = Path(f"/tmp/bambu-charts-{name}.html")
    existed = out.exists()
    try:
        with _open_charts_env(api_port) as opened:
            r = charts_tool.open_charts(name)
        return r, opened
    finally:
        if not existed:
            out.unlink(missing_ok=True)


def test_open_charts_url_for_an_ordinary_name_is_unchanged():
    r, opened = _open_charts("camdef-h2d", 4321)
    assert opened == ["http://localhost:4321/api/charts?printer=camdef-h2d"], opened
    assert r["output_path"] == "/tmp/bambu-charts-camdef-h2d.html" and r["opened"] is True, r


def test_open_charts_url_round_trips_an_awkward_printer_name():
    name = "camdef " + _AWKWARD
    r, opened = _open_charts(name, 4321)
    parts, q = _query(opened[0])
    assert (parts.scheme, parts.netloc, parts.path) == ("http", "localhost:4321", "/api/charts"), opened[0]
    assert parts.fragment == "" and q == {"printer": [name]}, (opened[0], q)


def test_open_charts_file_fallback_url_reaches_the_written_file_for_an_awkward_name():
    name = "camdef " + _AWKWARD
    r, opened = _open_charts(name, 0)
    parts = urllib.parse.urlsplit(opened[0])
    assert parts.scheme == "file" and parts.fragment == "" and parts.query == "", opened[0]
    assert urllib.parse.unquote(parts.path) == r["output_path"], (opened[0], r)
    ordinary, ordinary_opened = _open_charts("camdef-h2d", 0)
    assert ordinary_opened == ["file:///tmp/bambu-charts-camdef-h2d.html"], ordinary_opened


# --------------------------------------------------------------------------- stream server handlers

class _RecordingServer(mjpeg_server._MJPEGHTTPServer):
    """The real stream server, plus a list of the exceptions its handler threads raised (socketserver
    would print them and drop the connection, which a test cannot otherwise tell from a slow reply)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.handler_errors = []

    def handle_error(self, request, client_address):
        self.handler_errors.append(sys.exc_info()[1])


class _FakeRelay:
    """A real HTTP server standing in for the relay child: canned /stats, /snapshot.jpg and a
    /stream.mp4 that sends three fragments and ends, as the relay does when its camera session resets."""

    FRAGS = [b"ftypmoov-init", b"moofmdat-1", b"moofmdat-2"]

    def __init__(self):
        frags, outer = self.FRAGS, self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/stats":
                    body = json.dumps({"camera": "rtsps", "codec": "avc1.64C029", "packets_per_s": 29.9}).encode()
                    self._send(200, "application/json", body)
                elif path == "/snapshot.jpg":
                    self._send(200, "image/jpeg", b"\xff\xd8camdef-frame") if outer.has_frame else \
                        self._send(503, "text/plain", b"no frame yet")
                elif path == "/stream.mp4":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for f in frags:
                        self.wfile.write(f)
                        self.wfile.flush()
                        time.sleep(0.05)
                else:
                    self._send(404, "text/plain", b"not found")

            def _send(self, code, ctype, body):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.has_frame = True
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True).start()

    # the RelayProcess surface the stream server uses, over the real HTTP above
    def get(self, path, timeout=10.0):
        from camera.mse_relay import RelayProcess
        return RelayProcess.get(self, path, timeout)

    def open_stream(self, timeout=40.0):
        from camera.mse_relay import RelayProcess
        return RelayProcess.open_stream(self, timeout)

    def snapshot(self):
        from camera.mse_relay import RelayProcess
        return RelayProcess.snapshot(self)

    name = "fake"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@contextlib.contextmanager
def _stream_server(printer_name="", relay=None, on_idle=None):
    """A real stream server on an ephemeral loopback port, served by a real thread, over a fake relay."""
    own = relay is None
    relay = relay or _FakeRelay()
    srv = _RecordingServer(("127.0.0.1", 0), mjpeg_server._StreamHandler, relay,
                           printer_name=printer_name, on_idle=on_idle)
    thread = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)  # the poll shutdown() waits out
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)
        if own:
            relay.close()


def _http_get(srv, path):
    """(status, content_type, body). status is None when the handler dropped the connection."""
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), resp.read()
    except (http.client.HTTPException, ConnectionError) as exc:
        return None, None, repr(exc).encode()
    finally:
        conn.close()


def _qs(**params):
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def test_stream_mp4_is_the_relays_bytes_unchanged_until_the_relay_ends_it():
    with _stream_server() as srv:
        status, ctype, body = _http_get(srv, "/stream.mp4?cb=1")
        assert not srv.handler_errors, srv.handler_errors
    assert status == 200 and ctype == "video/mp4", (status, ctype)
    assert body == b"".join(_FakeRelay.FRAGS), body


def test_stats_and_snapshot_come_from_the_relay():
    relay = _FakeRelay()
    try:
        with _stream_server(relay=relay) as srv:
            status, ctype, body = _http_get(srv, "/stats")
            assert status == 200 and json.loads(body)["packets_per_s"] == 29.9, (status, body)
            status, ctype, body = _http_get(srv, "/snapshot")
            assert (status, ctype, body) == (200, "image/jpeg", b"\xff\xd8camdef-frame"), (status, ctype, body)
            relay.has_frame = False
            status, _c, _b = _http_get(srv, "/snapshot")
            assert status == 503, status
            assert not srv.handler_errors, srv.handler_errors
    finally:
        relay.close()


def test_a_dead_relay_answers_503_not_a_dropped_connection():
    relay = _FakeRelay()
    relay.close()   # nothing listens on its port any more
    with _stream_server(relay=relay) as srv:
        for path in ("/stream.mp4", "/stats", "/snapshot"):
            status, _c, body = _http_get(srv, path)
            assert status == 503, (path, status, body[:80])
        assert not srv.handler_errors, srv.handler_errors


def test_unknown_paths_are_404_and_the_old_mjpeg_route_is_gone():
    with _stream_server() as srv:
        for path in ("/stream", "/nope", "/stream.mjpg"):
            status, _c, _b = _http_get(srv, path)
            assert status == 404, (path, status)


def test_status_carries_no_server_side_fps():
    # The FPS gauge is the browser's own frame count against the relay's /stats input rate now.
    with _stream_server() as srv:
        srv.status_fn = lambda: {"gcode_state": "RUNNING"}
        status, _c, body = _http_get(srv, "/status")
    assert status == 200 and json.loads(body) == {"gcode_state": "RUNNING"}, body


def test_idle_stop_fires_after_the_last_viewer_leaves_and_not_before():
    fired = []
    with mock.patch.object(mjpeg_server, "_IDLE_STOP_S", 0.3), \
            _stream_server(on_idle=lambda: fired.append(1)) as srv:
        time.sleep(0.5)
        assert not fired, "armed with no viewer ever attached"
        _http_get(srv, "/stream.mp4")      # attaches, receives the fragments, detaches
        time.sleep(0.1)
        assert not fired, "fired before the idle delay"
        time.sleep(0.5)
        assert fired == [1], fired


def test_a_viewer_returning_inside_the_idle_delay_cancels_the_stop():
    fired = []
    with mock.patch.object(mjpeg_server, "_IDLE_STOP_S", 0.5), \
            _stream_server(on_idle=lambda: fired.append(1)) as srv:
        _http_get(srv, "/stream.mp4")
        srv.stream_client_added()           # a second viewer arrives inside the delay and stays
        time.sleep(0.8)
        assert not fired, fired
        srv.stream_client_removed()
        time.sleep(0.8)
        assert fired == [1], fired


def test_served_page_escapes_the_printer_name_in_the_title():
    # A name like '<b>&"x' went into <title> raw. The byte comparison with _HTML_PAGE is what the
    # browser receives: nothing but the title differs, so every JS backslash escape is intact.
    with _stream_server("<b>&\"x") as srv:
        status, ctype, body = _http_get(srv, "/")
    expected = "<title>Bambu Cam — &lt;b&gt;&amp;&quot;x</title>"
    assert status == 200 and ctype == "text/html; charset=utf-8", (status, ctype)
    assert expected.encode() in body, body[:400]
    assert body == mjpeg_server._HTML_PAGE.replace("<title>Bambu Cam</title>", expected, 1).encode(), \
        "served page differs from the template by more than the title"
    hostile = "</title><script>alert(1)</script>it's"
    with _stream_server(hostile) as srv:
        _s, _c, body = _http_get(srv, "/")
    page = body.decode()
    head = page.split("<style>", 1)[0]
    assert ("<title>Bambu Cam — &lt;/title&gt;&lt;script&gt;alert(1)&lt;/script&gt;it&#x27;s</title>" in head
            and page.count("<script") == 1), head
    with _stream_server("") as srv:
        _s, _c, body = _http_get(srv, "/")
    assert body == mjpeg_server._HTML_PAGE.encode(), "unnamed printer: page must be served unchanged"


def test_the_page_is_served_for_a_name_with_a_lone_surrogate():
    with _stream_server("a\ud800b") as srv:
        status, _c, body = _http_get(srv, "/")
    assert status == 200 and "<title>Bambu Cam — a?b</title>".encode() in body, (status, body[:200])


def test_served_page_plays_the_relay_stream_in_a_video_element():
    page = mjpeg_server._HTML_PAGE
    assert '<video id="stream"' in page and "fetch('/stream.mp4" in page, "the page must play /stream.mp4"
    assert "createImageBitmap" not in page and "fetch('/stream'" not in page, "MJPEG parser left behind"
    assert "isTypeSupported" in page and "revokeObjectURL" in page, "MSE guards from the relay page"
    assert "serverRate" in page and "fps_cap" not in page, "FPS must be judged against the measured rate"


_OPEN_HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const calls = { open: [], replace: [] };
const ctx = vm.createContext({
  URLSearchParams, setTimeout: () => {},
  window: { open: (u, n) => { calls.open.push([u, n]); return process.argv[4] === 'popup-blocked' ? null : { focus() {} }; },
            close() {} },
  location: { origin: 'http://h:1', search: process.argv[3], replace: u => calls.replace.push(u) },
});
vm.runInContext(script, ctx);
console.log(JSON.stringify(calls));
"""


def _run_open_page(body, search, mode="popup-ok"):
    """Execute the served /open page's script under node; None when node is not installed."""
    node = shutil.which("node")
    if node is None:
        return None
    scripts = re.findall(r"<script>(.*?)</script>", body.decode(), re.S)
    assert len(scripts) == 1, len(scripts)
    tmp = Path(tempfile.mkdtemp(prefix="open-"))
    try:
        (tmp / "page.js").write_text(scripts[0], encoding="utf-8")
        (tmp / "harness.js").write_text(_OPEN_HARNESS, encoding="utf-8")
        proc = subprocess.run([node, str(tmp / "harness.js"), str(tmp / "page.js"), search, mode],
                              capture_output=True, text=True, timeout=60)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert proc.returncode == 0, proc.stderr[-800:]
    return json.loads(proc.stdout)


def test_open_portal_opens_the_stream_page_in_the_named_window():
    with _stream_server() as srv:
        _s, _c, plain = _http_get(srv, "/open?name=bambu-h2d")
        _s, _c, legacy = _http_get(srv, f"/open?{_qs(name='bambu-h2d', resolution='720p', quality=50)}")
    assert b"location.origin+'/'," in plain and b"location.replace('/')" in plain, plain
    assert legacy == plain, "old resolution/quality parameters must be ignored, not forwarded"
    if _skip_without_node("test_open_portal_opens_the_stream_page_in_the_named_window"):
        return
    assert _run_open_page(plain, "?name=bambu-h2d") == {"open": [["http://h:1/", "bambu-h2d"]], "replace": []}
    assert _run_open_page(plain, "?name=bambu-h2d", "popup-blocked")["replace"] == ["/"]


_JS_STR_CASES = ["plain", "a'b", 'a"b', "a\\b", "</script>", "<!--x", "a\nb\rc", "\u2028\u2029", "\x00\x1f\x7f",
                 "caf\u00e9 \u2713", "'; alert(1); //", "\\'", "\\\\'"]


def test_js_str_makes_a_literal_that_round_trips_and_cannot_leave_the_script_block():
    # /open builds a URL-encoded path, so no reachable value needs this second layer today; it is
    # tested on its own so the literal stays correct for whatever is embedded next.
    for value in _JS_STR_CASES:
        lit = mjpeg_server._js_str(value)
        inner = re.sub(r"\\.", "", lit[1:-1], flags=re.S)          # drop each escape pair
        assert lit[0] == lit[-1] == "'" and "'" not in inner, (value, lit)
        assert "<" not in lit and "\n" not in lit and "\r" not in lit and "\u2028" not in lit and "\u2029" not in lit, (value, lit)
        assert all(ch >= " " for ch in lit), (value, lit)
    node = shutil.which("node")
    if node is None:
        print("SKIP test_js_str_makes_a_literal_that_round_trips_and_cannot_leave_the_script_block: "
              "node is not installed, the literals were not evaluated")
        return
    lits = [mjpeg_server._js_str(v) for v in _JS_STR_CASES]
    proc = subprocess.run([node, "-e", "const vm=require('vm');const l=JSON.parse(require('fs').readFileSync(0,'utf8'));"
                                       "console.log(JSON.stringify(l.map(x=>vm.runInNewContext(x))))"],
                          input=json.dumps(lits), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-800:]
    assert json.loads(proc.stdout) == _JS_STR_CASES, (lits, proc.stdout)


def test_hud_escapes_the_hms_link_and_the_code_label():
    # e.url went into href="..." and e.code into element content unescaped, the way e.msg was before
    # it went through escAttr.
    js = _hud_script()
    assert js.count("""href="'+escAttr(e.url)+'\"""") == 1, "hms link href is not escaped"
    assert js.count("escAttr(e.code||'error')") == 1, "hms code label is not escaped"
    if _skip_without_node("test_hud_hms_link_and_code_label_are_escaped"):
        return
    hms = [{"code": "<b>x", "msg": "m", "url": 'http://h/?a=1&b=" onmouseover="alert(1)'},
           {"code": "<i>y&z", "msg": "n", "url": ""}]
    (snap,) = _run_hud([_status("", hms)])
    html = snap["errors"]["html"]
    assert 'href="http://h/?a=1&amp;b=&quot; onmouseover=&quot;alert(1)"' in html, html
    assert "&lt;b&gt;x</a>" in html and "&lt;i&gt;y&amp;z</span>" in html, html
    assert "<b>" not in html and "<i>" not in html and 'onmouseover="' not in html, html
    assert html.count("<a ") == 1 and html.count("<span ") == 1, html


# Telemetry text reaches the HUD through /status: filament type and colour, nozzle temperatures. bpm falls back to "#" + the raw tray_color when it cannot name a colour, so
# printer-supplied text arrives with a leading "#". Every value that goes into innerHTML or an attribute
# is escaped (escAttr), forced to a number (Number) or checked against an allow-list. The tests feed the
# HUD script directly, so they hold even when build_active_filament has already cleaned the payload.

def _esc(t):
    return t.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def _swatch(colour):
    return ('<span style="display:inline-block;width:10px;height:10px;background:' + colour +
            ';border-radius:2px;vertical-align:middle;margin-right:4px;border:1px solid rgba(255,255,255,.2)"></span>')


def _filament_htmls(filaments):
    cases = [{"fn": "update", "watch": ["filament-row"],
              "arg": {"gcode_state": "RUNNING", "active_filament": f}} for f in filaments]
    return [snap["filament-row"]["html"] for snap in _run_hud(cases)]


_XSS_COLOURS = ['" onmouseover="alert(2)', '"><img src=x onerror=alert(1)>', "#1a2b3c\"><img src=x onerror=alert(1)>",
                "#1a2b3c;background:url(javascript:alert(1))", "red;background:url(javascript:alert(1))",
                "#12345", "#1234567", "notacolor"]
_XSS_TYPES = ["<img src=x onerror=alert(1)>", '"><script>alert(1)</script>', "PLA</span><img src=x onerror=alert(1)>",
              'a "quoted" <b>&</b> word']


def test_hud_filament_row_renders_ordinary_values_unchanged():
    if _skip_without_node("test_hud_filament_row_renders_ordinary_values_unchanged"):
        return
    got = _filament_htmls([{"type": "PLA", "color": "#1a2b3c", "remaining_pct": 54},
                           {"type": "ABS", "color": "1a2b3c", "remaining_pct": 0},
                           {"type": "PETG", "color": "#1a2b3cff", "remaining_pct": 7},
                           {"type": "TPU", "color": "", "remaining_pct": 100},
                           {"type": "", "color": "#FF0000", "remaining_pct": 0}])
    want = [_swatch("#1a2b3c") + '<span class="val">PLA</span> <span class="dim">54%</span>',
            _swatch("#1a2b3c") + '<span class="val">ABS</span>',
            _swatch("#1a2b3cff") + '<span class="val">PETG</span> <span class="dim">7%</span>',
            _swatch("#888") + '<span class="val">TPU</span> <span class="dim">100%</span>',
            _swatch("#FF0000") + '<span class="val">\u2014</span>']
    assert got == want, got


def test_hud_filament_colour_cannot_leave_the_style_attribute():
    if _skip_without_node("test_hud_filament_colour_cannot_leave_the_style_attribute"):
        return
    got = _filament_htmls([{"type": "PLA", "color": c, "remaining_pct": 0} for c in _XSS_COLOURS])
    want = _swatch("#888") + '<span class="val">PLA</span>'
    bad = [(c, h) for c, h in zip(_XSS_COLOURS, got) if h != want]
    assert not bad, f"a hostile colour changed the swatch markup: {bad}"


def test_hud_filament_type_is_escaped_into_the_row():
    if _skip_without_node("test_hud_filament_type_is_escaped_into_the_row"):
        return
    got = _filament_htmls([{"type": t, "color": "#1a2b3c", "remaining_pct": 0} for t in _XSS_TYPES])
    for t, h in zip(_XSS_TYPES, got):
        assert h == _swatch("#1a2b3c") + '<span class="val">' + _esc(t) + '</span>', (t, h)
        assert "<img" not in h and "<script" not in h and "<b>" not in h, (t, h)


def test_hud_nozzle_temperature_is_numeric_and_ordinary_values_are_unchanged():
    if _skip_without_node("test_hud_nozzle_temperature_is_numeric_and_ordinary_values_are_unchanged"):
        return
    hostile = "<img src=x onerror=alert(1)>"
    cases = [{"fn": "update", "watch": ["nozzles", "fans", "humidity-row"],
              "arg": {"gcode_state": "RUNNING",
                      "nozzles": [{"id": 0, "temp": 215.3, "target": 220}],
                      "part_cooling_pct": 100, "aux_pct": 0, "ams_humidity_index": 2}},
             {"fn": "update", "watch": ["nozzles", "fans"],
              "arg": {"gcode_state": "RUNNING",
                      "nozzles": [{"id": 0, "temp": hostile, "target": 0}, {"id": 1, "temp": 1, "target": hostile}],
                      "part_cooling_pct": hostile, "aux_pct": hostile}}]
    ordinary, hostile_snap = _run_hud(cases)
    assert ordinary["nozzles"]["html"] == ('<div class="row"><span class="lbl">Nozzle</span>'
                                           '<span class="ok">215.3\u00b0C / 220\u00b0C</span></div>'), ordinary
    assert ordinary["fans"]["html"] == '<div class="row"><span class="lbl">Part</span><span class="val">100%</span></div>', ordinary
    assert ordinary["humidity-row"]["html"] == '<span style="color:#ffcc40">&#x1F4A7; Humid 2/5</span>', ordinary
    for el in ("nozzles", "fans"):
        assert "<img" not in hostile_snap[el]["html"], hostile_snap[el]


# --------------------------------------------------------------------------- job monitor: job start

def _ast_of(rel):
    return ast.parse((REPO / rel).read_text())


def test_job_monitor_defines_its_idle_states_once():
    # Two module-level assignments, the later one silently winning, is how the reset ended up keyed on
    # a set nobody reading the top of the file would believe.
    tree = _ast_of("camera/job_monitor.py")
    defs = [n.lineno for n in ast.walk(tree)
            if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_IDLE_STATES" for t in n.targets))
            or (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "_IDLE_STATES")]
    assert len(defs) == 1, f"_IDLE_STATES is defined {len(defs)} times, at lines {defs}"


_JOB_STARTS = [(prev, new) for prev in (None, "IDLE", "FINISH", "FAILED", "SLICING", "INIT", "", "PREPARE")
               for new in ("RUNNING", "PAUSE")]
_NOT_JOB_STARTS = [("PAUSE", "RUNNING"), ("RUNNING", "PAUSE"), ("RUNNING", "FINISH"), ("RUNNING", "FAILED"),
                   ("PAUSE", "FINISH"), ("PAUSE", "FAILED"), ("IDLE", "PREPARE"), ("PREPARE", "FAILED"),
                   ("FINISH", "IDLE")]


def _watch_after(prev, new, name="camdef-trans"):
    """Judge one picture, then deliver gcode_state prev -> new. Returns what of the watch's job is left:
    the judged count, the history rows and the frame score."""
    state = BambuState(gcode_state="RUNNING")
    with _watch_env(state, _job(0, subtask_name="camdef-job"), jpeg=_jpeg()):
        mon = job_monitor._PrinterMonitor(name)
        mon._watch_tick()
        mon._last_gcode_state = prev
        state.gcode_state = new
        mon.on_update()
        view = mon.watch_view()
        return view["judged"], len(mon.watch_history()), view["frame_score"]


def test_a_job_start_from_any_state_a_job_can_start_from_starts_the_watch_over():
    # bpm's gcode_state is a plain string ("IDLE", "PREPARE", "RUNNING", "PAUSE", "FINISH", "FAILED",
    # "SLICING", "INIT"; there is no GcodeState enum). A print normally goes PREPARE -> RUNNING, and
    # the reset never fired for that transition.
    failures = [(prev, new) for prev, new in _JOB_STARTS if _watch_after(prev, new) != (0, 0, None)]
    assert not failures, f"{len(failures)} job starts left the previous job's watch state, e.g. {failures[:3]}"


def test_pause_and_resume_within_a_job_do_not_reset_the_watch():
    # The control for the reset above: a transition inside a job, or into a state that is not a start,
    # leaves the picture judged and its history row in place.
    failures = [(prev, new) for prev, new in _NOT_JOB_STARTS if _watch_after(prev, new)[:2] != (1, 1)]
    assert not failures, f"transitions that must not reset the watch: {failures}"


# --------------------------------------------------------------------------- layer stall count

def _stall_monitor(name, gcode_state="RUNNING", layer=3):
    state = BambuState(gcode_state=gcode_state)
    job = _job(0, current_layer=layer, subtask_name="camdef-job")
    return state, job, job_monitor._PrinterMonitor(name)  # the job is named, so a tick can judge


def test_stall_count_is_unknown_before_any_telemetry_and_once_telemetry_is_old():
    state, job, mon = _stall_monitor("camdef-stall-old")
    with _env(state, job):
        assert mon.layer_stall_minutes() is None, "no telemetry yet must read unknown, not zero"
        mon.on_update()
        assert mon.layer_stall_minutes() == 0.0
        mon._layer_since -= 600
        mon._last_update_time -= job_monitor.TELEMETRY_STALE_S + 1
        assert mon.layer_stall_minutes() is None, "old telemetry must read unknown, not a count"
        assert mon.telemetry_age_s() > job_monitor.TELEMETRY_STALE_S, mon.telemetry_age_s()
    assert job_monitor._PrinterMonitor("camdef-stall-none").telemetry_age_s() is None
    assert job_monitor.layer_stall_minutes("camdef-no-such-printer") is None


def test_stall_count_grows_on_one_layer_and_restarts_on_a_new_layer():
    state, job, mon = _stall_monitor("camdef-stall-run")
    with _env(state, job):
        mon.on_update()
        mon._layer_since -= 12 * 60
        mon.on_update()
        assert mon.layer_stall_minutes() == 12.0, mon.layer_stall_minutes()
        job.current_layer = 4
        mon.on_update()
        assert mon.layer_stall_minutes() == 0.0, "a new layer must restart the count"


def test_stall_count_is_zero_when_not_running_and_restarts_on_resume():
    for quiet in ("PAUSE", "PREPARE", "IDLE", "FINISH", "FAILED"):
        state, job, mon = _stall_monitor("camdef-stall-" + quiet.lower(), gcode_state=quiet)
        with _env(state, job):
            mon.on_update()
            mon._layer_since -= 30 * 60
            assert mon.layer_stall_minutes() == 0.0, quiet
    state, job, mon = _stall_monitor("camdef-stall-resume", gcode_state="PAUSE")
    with _env(state, job):
        mon.on_update()
        mon._layer_since -= 30 * 60
        state.gcode_state = "RUNNING"
        mon.on_update()
        assert mon.layer_stall_minutes() == 0.0, "a long pause must not read as a stall on resume"


def test_stall_count_is_in_the_health_file_and_the_progress_tool():
    import tools.state as state_tool
    state, job, mon = _stall_monitor("camdef-stall-file")
    job.stage_id, job.stage_name = 1, parseStage(1)
    printer = _printer()
    printer._skipped_objects = []
    with _watch_env(state, job, printer=printer):
        mon.on_update()
        mon._layer_since -= 6 * 60
        mon._watch_tick()
        saved = json.loads(job_monitor._persist_path("camdef-stall-file").read_text())
        assert saved["layer_stall_minutes"] == 6.0, saved
        assert 0.0 <= saved["telemetry_age_s"] < 5.0, saved
        job_monitor._monitors["camdef-stall-file"] = mon
        try:
            assert state_tool.get_print_progress("camdef-stall-file")["layer_stall_minutes"] == 6.0
        finally:
            del job_monitor._monitors["camdef-stall-file"]


def test_the_consumers_of_the_hms_list_use_the_active_rule():
    import inspect
    assert "_active_hms(" in inspect.getsource(camera_tool._build_status), "camera status counts every device_hms"


def test_a_judged_picture_carries_the_stall_count_and_the_telemetry_age():
    """The full path, run and read back: after each judged picture the watch's health part carries both."""
    state, job, mon = _stall_monitor("camdef-stall-full")
    with _watch_env(state, job):
        mon.on_update()
        for stale, stall in ((0, 12.0), (job_monitor.TELEMETRY_STALE_S + 1, None)):
            now = job_monitor.time.monotonic()
            mon._layer_since, mon._last_update_time = now - 12 * 60, now - stale
            mon._watch_tick()
            with mon._lock:
                part = mon._health_part_locked()
            assert part["layer_stall_minutes"] == stall, (stale, part)
            assert stale <= part["telemetry_age_s"] < stale + 60, (stale, part)


def test_a_tick_whose_state_read_overlaps_a_reset_judges_nothing():
    # A new job's reset lands while the tick reads the session state: the tick belongs to the old job and
    # must leave no picture, no history row and no judged count behind.
    state = BambuState(gcode_state="RUNNING")
    with _watch_env(state, _job(0, subtask_name="camdef-job"), jpeg=_jpeg()):
        mon = job_monitor._PrinterMonitor("camdef-tick-race")
        real_get_state = sm_mod.session_manager.get_state
        reads = []

        def get_state(name):
            if not reads:
                mon._job_generation += 1
            reads.append(name)
            return real_get_state(name)

        sm_mod.session_manager.get_state = get_state
        mon._watch_tick()
        view = mon.watch_view()
    assert reads, "the tick never read the session state"
    assert view["judged"] == 0 and mon.watch_history() == [], view


def test_every_public_name_of_the_job_monitor_is_named_by_another_file():
    """A public name that nothing else in the tree names is dead surface."""
    import os
    import re

    jm = REPO / "camera" / "job_monitor.py"
    tree = ast.parse(jm.read_text())
    names = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    texts = []
    for dirpath, dirnames, filenames in os.walk(REPO):
        dirnames[:] = [d for d in dirnames if d not in (".venv", "generated", "__pycache__", ".git")]
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.suffix == ".py" and path != jm:
                texts.append(path.read_text(errors="ignore"))
    unnamed = sorted(n for n in names if not n.startswith("_")
                     and not any(re.search(rf"\b{n}\b", text) for text in texts))
    assert not unnamed, f"public names of camera/job_monitor.py that no other file names: {unnamed}"


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {exc!r}"[:600])
    sys.exit(1 if failed else 0)
