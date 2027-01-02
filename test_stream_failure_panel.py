"""Tests for the stream page's FAILURE WATCH panel and the routes behind it.

The routes run on a real local server with the job monitor and detector settings stubbed. The page
script runs under node with a stand-in DOM, fetch and clock; the canvas stand-in records every call
and property set, so chart rules can be read back. Nothing touches a printer or the network. Without
node (on PATH or under ~/.nvm) the node tests print SKIPPED.

Run directly (no pytest needed):  .venv/bin/python3 test_stream_failure_panel.py
"""

import contextlib
import glob
import http.client
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from camera import job_monitor, mjpeg_server  # noqa: E402

OLD_WORDS = ("success", "confidence", "verdict", "anomaly", "strand", "hot_pct", "radar", "job health")
WATCH_KEYS = ("state", "reason", "stage", "detail", "judged", "lift", "print_lift", "misses", "frame_score",
              "frame_age_s", "run_id", "gcode_state", "job_name", "layer", "total_layers", "progress_pct",
              "remaining_min", "layer_stall_minutes", "telemetry_age_s", "last")
REASON_TEXT = {"no_detector": "no detector is set up", "no_camera": "this printer has no camera",
               "no_picture": "no picture from the camera", "too_dark": "the picture is too dark",
               "same_picture": "the picture stands still", "detector_down": "the detector does not answer",
               "light_off": "the chamber light is off", "stale": "no reading for a minute",
               "constructor": "constructor"}
# (view overrides, word, colour class, reason line)
WORD_CASES = [
    ({"state": "clear"}, "CLEAR", "wc-green", ""),
    ({"state": "starting", "judged": 12}, "STARTING", "wc-grey", "judged 12 of 30"),
    ({"state": "suspect"}, "SUSPECT", "wc-amber", ""),
    ({"state": "failing"}, "FAILING", "wc-red", ""),
    ({"state": "not_watching", "reason": "no_job"}, "STANDBY", "wc-grey", "no print is running"),
    ({"state": "not_watching", "reason": "paused"}, "STANDBY", "wc-grey", "the print is paused"),
    ({"state": "not_watching", "reason": "stage", "stage": "Heating bed"}, "STANDBY", "wc-grey", "Heating bed"),
    ({"state": "not_watching", "reason": "waiting"}, "STANDBY", "wc-grey", "waiting for the first picture"),
    *[({"state": "not_watching", "reason": r}, "NOT WATCHING", "wc-amber", t) for r, t in REASON_TEXT.items()],
    ({"state": "mystery", "reason": "weird_reason"}, "mystery", "wc-amber", "weird_reason"),
]
# The trend chart's canvas is 170 x 70 (the stand-in reports no size, so the page's defaults apply).
W_, H_ = 170, 70


def _watch(**over):
    """A get_watch answer: a failing print with its last judged frame."""
    last = {"state": "failing", "lift": 0.81, "print_lift": 0.2, "frame_score": 0.9, "boxes": [],
            "frame_width": 640, "frame_height": 480, "judged_at": "2027-01-02T10:00:00+00:00",
            "job_name": "example.3mf", "run_id": "run-a", "past": False}
    view = {"state": "failing", "reason": "", "stage": "", "detail": "", "judged": 40, "lift": 0.81,
            "print_lift": 0.2, "misses": 0, "frame_score": 0.9, "frame_age_s": 3.2, "run_id": "run-a",
            "gcode_state": "RUNNING", "job_name": "example.3mf", "layer": 12, "total_layers": 100,
            "progress_pct": 12, "remaining_min": 40, "layer_stall_minutes": 0.5, "telemetry_age_s": 1.0,
            "last": last}
    view.update(over)
    return view


def _page(**over):
    """What /job_state answers for the page: the watch, its history and the detector texts."""
    view = dict(_watch(), history=[], printer_detectors=None)
    view.update(over)
    return view


def _at(judged_at, **over):
    """A judged reading as the watch's last: its picture time and job."""
    return dict(_watch()["last"], judged_at=judged_at, **over)


@contextlib.contextmanager
def _served(printer_name="example-printer", *, watch=None, history=(), picture=None, settings=None, boom=False):
    """A real server on 127.0.0.1 for one printer, with the monitor and the detector settings stubbed."""
    srv = mjpeg_server._MJPEGHTTPServer(("127.0.0.1", 0), mjpeg_server._StreamHandler, None,
                                        printer_name=printer_name)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    getter = mock.Mock(side_effect=RuntimeError("boom")) if boom else mock.Mock(return_value=watch)
    with contextlib.ExitStack() as stack:
        stack.callback(lambda: (srv.shutdown(), srv.server_close()))
        stack.enter_context(mock.patch.object(job_monitor, "get_watch", getter))
        stack.enter_context(mock.patch.object(job_monitor, "get_watch_history", return_value=list(history)))
        stack.enter_context(mock.patch.object(job_monitor, "get_watch_picture", return_value=picture))
        stack.enter_context(mock.patch("tools.detectors.get_detector_settings", return_value=settings or {}))
        yield srv


def _get(srv, path):
    """(status, headers, body) of one GET."""
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def _refuse(name):
    raise ValueError(f"{name} is not JSON")


def test_job_state_without_a_printer_name_is_400_no_printer_and_no_store():
    with _served("") as srv:
        status, headers, body = _get(srv, "/job_state")
    assert status == 400 and json.loads(body) == {"error": "no_printer"}, (status, body)
    assert headers.get("Cache-Control") == "no-store", headers


def test_job_state_with_no_monitor_is_200_waiting_with_every_field_null():
    with _served(watch=None) as srv:
        status, headers, body = _get(srv, "/job_state")
    data = json.loads(body)
    assert status == 200 and data["state"] == "not_watching" and data["reason"] == "waiting", data
    assert set(data) == set(WATCH_KEYS) | {"history", "printer_detectors"}, sorted(data)
    assert all(data[k] is None for k in WATCH_KEYS if k not in ("state", "reason")), data
    assert data["history"] == [] and data["printer_detectors"] is None, data
    assert headers.get("Cache-Control") == "no-store", headers


def test_job_state_answers_the_detector_texts_from_the_shared_function_and_a_detector_error_as_null():
    settings = {
        "spaghetti_detector": {"enabled": True, "sensitivity": "low", "supported": True},
        "buildplate_marker_detector": {"enabled": False, "supported": True},
        "airprinting_detector": {"enabled": True, "sensitivity": "medium", "supported": True},
        "nozzle_blob_detect": {"enabled": True, "supported": False},
        "air_print_detect": {"enabled": False, "supported": True},
    }
    with _served(watch=_watch(), settings=settings) as srv:
        status, _, body = _get(srv, "/job_state")
    data = json.loads(body)
    assert status == 200 and data["state"] == "failing" and data["lift"] == 0.81, data
    assert data["printer_detectors"] == {"spaghetti_detector": "on, low", "buildplate_marker_detector": "off",
                                         "airprinting_detector": "on, medium", "air_print_detect": "off"}, data
    with _served(watch=_watch(), settings={"error": "Printer 'x' not connected"}) as srv:
        status, _, body = _get(srv, "/job_state")
    assert status == 200 and json.loads(body)["printer_detectors"] is None, body[:200]
    assert not hasattr(mjpeg_server, "_printer_detectors") and not hasattr(mjpeg_server, "_detector_texts")


def test_job_state_turns_nan_and_infinity_into_null_and_history_rows_into_ts_lift_score():
    watch = _watch(lift=float("nan"), print_lift=float("inf"), frame_score=float("-inf"),
                   layer_stall_minutes=float("nan"))
    watch["last"]["lift"] = float("nan")
    rows = [{"ts": float(i), "lift": 0.25, "frame_score": 0.5} for i in range(400)]
    rows[-2] = {"ts": 398.0, "lift": float("nan"), "frame_score": 0.3}
    rows[-1] = {"ts": 399.0, "lift": 0.5, "frame_score": None}
    with _served(watch=watch, history=rows) as srv:
        status, _, body = _get(srv, "/job_state")
    assert status == 200 and b"NaN" not in body and b"Infinity" not in body, body[:200]
    data = json.loads(body, parse_constant=_refuse)
    assert data["lift"] is None and data["print_lift"] is None and data["frame_score"] is None, data
    assert data["layer_stall_minutes"] is None and data["last"]["lift"] is None, data
    assert len(data["history"]) == 360 and data["history"][0] == [40.0, 0.25, 0.5], data["history"][:1]
    assert data["history"][-2:] == [[398.0, None, 0.3], [399.0, None, None]], data["history"][-2:]


def test_job_state_answers_500_and_logs_the_error_when_the_monitor_raises():
    with mock.patch.object(mjpeg_server.log, "error") as logged, _served(boom=True) as srv:
        status, headers, body = _get(srv, "/job_state")
    assert status == 500 and json.loads(body)["error"] == "internal_error", (status, body)
    assert headers.get("Cache-Control") == "no-store" and logged.called, (headers, logged.call_args_list)


def test_failure_picture_is_the_judged_jpeg_and_204_or_500_and_every_answer_is_no_store():
    jpeg = b"\xff\xd8\xff\xe0example"
    with _served(picture=jpeg) as srv:
        status, headers, body = _get(srv, "/failure_picture")
    assert status == 200 and headers.get("Content-Type") == "image/jpeg" and body == jpeg, (status, headers)
    assert headers.get("Cache-Control") == "no-store", headers
    with _served(picture=None) as srv:
        status, headers, _ = _get(srv, "/failure_picture")
    assert status == 204 and headers.get("Cache-Control") == "no-store", (status, headers)
    with _served("", picture=jpeg) as srv:
        assert _get(srv, "/failure_picture")[0] == 204
    with mock.patch.object(mjpeg_server.log, "error") as logged, _served(watch=_watch()) as srv, \
            mock.patch.object(job_monitor, "get_watch_picture", side_effect=RuntimeError("boom")):
        status, headers, _ = _get(srv, "/failure_picture")
    assert status == 500 and headers.get("Cache-Control") == "no-store" and logged.called, (status, headers)


def test_the_old_routes_and_old_panel_words_are_gone():
    with _served(watch=_watch()) as srv:
        assert [_get(srv, p)[0] for p in ("/annotated", "/factors_radar")] == [404, 404]
    assert not hasattr(mjpeg_server._StreamHandler, "_serve_monitor_png")
    assert not hasattr(mjpeg_server._StreamHandler, "_serve_annotated")
    text = (Path(__file__).resolve().parent / "camera" / "mjpeg_server.py").read_text(encoding="utf-8").lower()
    assert not [w for w in OLD_WORDS if w in text], [w for w in OLD_WORDS if w in text]


def _page_script():
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", mjpeg_server._HTML_PAGE, re.S)
    assert len(scripts) == 1, len(scripts)
    return scripts[0]


def _failure_section():
    script = _page_script()
    return script[script.index("// Failure watch panel"): script.index("// Live video")]


def _panel_rule():
    rule = re.search(r"#fw-panel\{([^}]*)\}", mjpeg_server._HTML_PAGE)
    assert rule, "no #fw-panel rule"
    return rule.group(1)


def _node():
    if shutil.which("node"):
        return shutil.which("node")
    found = sorted(glob.glob(str(Path.home() / ".nvm/versions/node/*/bin/node")))
    return found[-1] if found else None


def _no_node():
    if _node() is None:
        print("SKIPPED: node is not on PATH, the page script was not run")
        return True
    return False


def test_the_panel_is_always_shown_scrolls_inside_the_window_and_its_word_is_never_blank():
    page = mjpeg_server._HTML_PAGE
    rule = _panel_rule()
    assert "display:flex" in rule and "display:none" not in rule, rule
    assert "overflow-y:auto" in rule and "overflow:hidden" not in rule, rule
    assert "#fw-panel>*{flex-shrink:0}" in page and "max-height:calc(100vh - 132px)" in page, "panel scroll"
    assert 'id="fw-word" class="fw-word wc-amber">—<' in page, "the word has a value before the first answer"


def test_the_layout_rules_hold_for_phone_and_desktop_windows_and_the_word_and_detector_rows_fit():
    page = mjpeg_server._HTML_PAGE
    media = page[page.index("@media (max-width:520px)"): page.index("</style>")]
    assert "left:16px;right:14px;top:auto;bottom:52px;width:auto" in media, media
    assert "max-height:max(120px,calc(100vh - 460px))" in media and "#fw-panel.hp-wide{width:auto}" in media, media
    assert "font:800 20px/1.1 'Courier New',monospace;white-space:nowrap" in page, "the word must fit 158 px"
    assert ".fw-row .val{white-space:nowrap" in page, "detector rows"
    panel = re.search(r"#fw-panel\{.*?\}", page, re.S).group()
    assert "overflow-wrap:anywhere" in panel, "a long job name or detail runs out of the panel"
    assert "#fw-panel.hp-wide .fw-pic{max-height:calc(100vh - 200px)}" in page and "object-fit:contain" in page
    assert "if(window.innerWidth<=520)" in page and "'preview-body').classList.add('collapsed')" in page
    assert "fwWideToggle(this)" in page and "scrollIntoView" in page


# Stand-in DOM, fetch and clock for the served page script. A step is run (one page call), value (an
# expression's result), snap (element state by id), poll (one /job_state round with its reply) or status
# (one /status round with its body). Canvas calls and property sets are recorded in each element's ops.
_HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const W = Number(process.argv[3] || 1200), H = Number(process.argv[4] || 800);
const steps = JSON.parse(fs.readFileSync(0, 'utf8'));
let clock = 1e12, jobReply, statusBody = {};
let timerSeq = 0; const timers = new Map();
class FakeDate extends Date { static now() { return clock; } }
function canvasCtx(ops) {
  return new Proxy({}, {
    get: (t, p) => (p === 'createLinearGradient' ? () => ({ addColorStop() {} })
      : (...a) => { if (p === 'clearRect') ops.length = 0; ops.push([p, ...a]); }),
    set: (t, p, v) => { ops.push([p, v]); return true; },
  });
}
function makeEl(id) {
  const classes = new Set(), kids = [], ops = [];
  let text = '', src = '';
  const el = { id, innerHTML: '', className: '', style: {}, offsetWidth: 0, offsetHeight: 0, srcSets: 0,
               children: kids, ops };
  Object.defineProperty(el, 'textContent', { get: () => text, set: v => { text = String(v); kids.length = 0; } });
  Object.defineProperty(el, 'src', { get: () => src, set: v => { src = String(v); el.srcSets += 1; } });
  el.classList = {
    add: c => { classes.add(c); }, remove: c => { classes.delete(c); }, contains: c => classes.has(c),
    toggle: c => { if (classes.has(c)) { classes.delete(c); return false; } classes.add(c); return true; },
  };
  el.appendChild = c => { kids.push(c); return c; };
  el.getContext = () => canvasCtx(ops);
  el.querySelector = () => makeEl('child');
  el.scrollIntoView = () => { ops.push(['scrollIntoView']); };
  el.listeners = {};
  Object.assign(el, {
    removeAttribute() {}, play: () => Promise.resolve(), load() {},
    addEventListener: (t, f) => { (el.listeners[t] = el.listeners[t] || []).push(f); },
    removeEventListener: (t, f) => { el.listeners[t] = (el.listeners[t] || []).filter(g => g !== f); },
  });
  return el;
}
const els = {};
const document = {
  getElementById: id => els[id] || (els[id] = makeEl(id)),
  querySelector: () => makeEl('q'), querySelectorAll: () => [], createElement: () => makeEl('made'),
};
function fetch(url) {
  if (url.startsWith('/job_state')) {
    ctx.jobFetches += 1;
    if (jobReply === undefined) return new Promise(() => {});
    const r = jobReply;
    if (r.fail) return Promise.reject(new Error('down'));
    return Promise.resolve({ ok: r.status < 300, status: r.status, json: () => Promise.resolve(r.body) });
  }
  if (url.startsWith('/status')) return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(statusBody) });
  return Promise.resolve({ ok: true, status: 200, headers: { get: () => 'application/json' }, json: () => Promise.resolve({}) });
}
const ctx = vm.createContext({
  document, fetch, Date: FakeDate, encodeURIComponent, console, jobFetches: 0,
  window: { open() {}, innerWidth: W, innerHeight: H },
  setInterval() {}, clearInterval() {}, requestAnimationFrame() {},
  setTimeout: fn => { const id = ++timerSeq; timers.set(id, fn); return id; },
  clearTimeout: id => { timers.delete(id); },
  performance: { now: () => clock }, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  location: { search: '', origin: 'http://x' }, navigator: { userAgent: 'test' },
  URLSearchParams, AbortController, Uint8Array, TextDecoder, Image: function () {},
});
vm.runInContext(script, ctx);
const flush = () => new Promise(r => setImmediate(r));
function snap(id) {
  const e = document.getElementById(id);
  return { text: e.textContent, cls: e.className, html: e.innerHTML, display: e.style.display,
           hidden: e.classList.contains('hidden'), collapsed: e.classList.contains('collapsed'),
           wide: e.classList.contains('hp-wide'), src: e.src, srcSets: e.srcSets, ops: e.ops.slice(),
           rows: e.children.map(row => row.children.map(cell => cell.textContent)) };
}
async function settle(n) { for (let i = 0; i < n; i++) await flush(); }
(async () => {
  const out = [];
  await settle(2);
  for (const s of steps) {
    try {
      if (s.op === 'run') vm.runInContext(s.code, ctx);
      else if (s.op === 'value') out.push(vm.runInContext(s.code, ctx));
      else if (s.op === 'snap') out.push(Object.fromEntries(s.ids.map(id => [id, snap(id)])));
      else if (s.op === 'poll') { clock += s.advance_ms; jobReply = s.reply; vm.runInContext('fwPollJobState()', ctx); await settle(4); }
      else if (s.op === 'status') { statusBody = s.body; vm.runInContext('_hpPoll()', ctx); await settle(4); }
      else if (s.op === 'timers') { for (const [id, fn] of [...timers]) { timers.delete(id); fn(); } }
      else if (s.op === 'transitionend') {
        for (const f of [...(document.getElementById('fw-panel').listeners.transitionend || [])]) f();
      }
      await flush();
    } catch (e) { out.push({ error: String((e && e.stack) || e) }); }
  }
  console.log(JSON.stringify(out));
})();
"""


def _run_page(steps, width=1200, height=800):
    """Run the served page script under node through ``steps``; returns the outputs in order."""
    tmp = Path(tempfile.mkdtemp(prefix="fw-page-"))
    try:
        (tmp / "page.js").write_text(_page_script(), encoding="utf-8")
        (tmp / "harness.js").write_text(_HARNESS, encoding="utf-8")
        proc = subprocess.run([_node(), str(tmp / "harness.js"), str(tmp / "page.js"), str(width), str(height)],
                              input=json.dumps(steps), capture_output=True, text=True, timeout=60)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert proc.returncode == 0, proc.stderr[-800:]
    out = json.loads(proc.stdout)
    assert not [o for o in out if isinstance(o, dict) and "error" in o], out
    return out


def _good(view):
    return {"op": "run", "code": "fwJobGood(" + json.dumps(view) + ")"}


def _run(code):
    return {"op": "run", "code": code}


def _value(code):
    return {"op": "value", "code": code}


def _snap(*ids):
    return {"op": "snap", "ids": list(ids)}


def _poll(reply, advance_ms=9000):
    return {"op": "poll", "reply": reply, "advance_ms": advance_ms}


def _snaps(out, key):
    return [o for o in out if isinstance(o, dict) and key in o]


def _strokes(ops):
    """Every stroke as (colour, path); a path is a list of (op, x, y) for moveTo and lineTo calls."""
    strokes, colour, path = [], None, []
    for op in ops:
        if op[0] == "strokeStyle":
            colour = op[1]
        elif op[0] == "beginPath":
            path = []
        elif op[0] in ("moveTo", "lineTo"):
            path.append((op[0], op[1], op[2]))
        elif op[0] == "stroke":
            strokes.append((colour, path))
    return strokes


def _y(value, top, bottom=0.0):
    return H_ - 2 - (value - bottom) / (top - bottom) * (H_ - 4)


def test_the_word_table_gives_each_state_and_reason_its_word_colour_and_text():
    if _no_node():
        return
    steps = []
    for over, _word, _colour, _reason in WORD_CASES:
        steps += [_good(_page(**over)), _snap("fw-word", "fw-reason")]
    snaps = _snaps(_run_page(steps), "fw-word")
    assert len(snaps) == len(WORD_CASES), len(snaps)
    for (over, word, colour, reason), got in zip(WORD_CASES, snaps):
        assert got["fw-word"]["text"] == word and colour in got["fw-word"]["cls"].split(), (over, got)
        assert got["fw-reason"]["text"] == reason, (over, got["fw-reason"])


def test_no_answer_after_three_bad_polls_and_a_good_answer_starts_the_count_again():
    if _no_node():
        return
    steps = [_poll({"status": 200, "body": _page()}),
             _poll({"fail": True}), _poll({"status": 500, "body": {}}), _snap("fw-word"),
             _poll({"status": 200, "body": _page()}),
             _poll({"fail": True}), _poll({"fail": True}), _snap("fw-word"),
             _poll({"fail": True}), _snap("fw-word", "fw-reason", "fw-lift", "fw-age", "fw-sec-picture")]
    out = _run_page(steps)
    words = [s["fw-word"]["text"] for s in _snaps(out, "fw-word")]
    assert words == ["FAILING", "FAILING", "NO ANSWER"], words
    last = _snaps(out, "fw-lift")[-1]
    assert last["fw-reason"]["text"] == "" and last["fw-lift"]["text"] == "—" and last["fw-age"]["text"] == "—"
    assert last["fw-sec-picture"]["hidden"], last


def test_a_200_answer_with_an_error_counts_as_a_bad_poll():
    if _no_node():
        return
    steps = [_poll({"status": 200, "body": {"error": "no_printer"}}), _poll({"status": 200, "body": {"error": "x"}}),
             _poll({"status": 200, "body": {"error": "x"}}), _snap("fw-word")]
    (got,) = _snaps(_run_page(steps), "fw-word")
    assert got["fw-word"]["text"] == "NO ANSWER", got


def test_no_answer_clears_the_trend_and_a_new_run_clears_both_temperature_histories_and_the_bed_draws_its_own():
    if _no_node():
        return
    steps = [_good(_page(run_id="run-a", history=[[1.0, 0.3, 0.3], [2.0, 0.5, 0.5]])),
             _poll({"fail": True}), _poll({"fail": True}), _poll({"fail": True}), _snap("fw-trend"),
             _good(_page(run_id="run-a")),
             {"op": "status", "body": {"bed_temp": 55, "nozzles": [{"temp": 210}]}},
             {"op": "status", "body": {"bed_temp": 56, "nozzles": [{"temp": 212}]}},
             _snap("fw-bd-canvas", "fw-nz-canvas"),
             _good(_page(run_id="run-b")), _value("_fwBeds.length"), _value("_fwNozzles.length")]
    out = _run_page(steps)
    (trend,) = _snaps(out, "fw-trend")
    assert not [p for c, p in _strokes(trend["fw-trend"]["ops"]) if c == "#60d080" and p], trend
    bed, nozzle = _snaps(out, "fw-bd-canvas")[0]["fw-bd-canvas"], _snaps(out, "fw-nz-canvas")[0]["fw-nz-canvas"]
    bed_labels = [o[1] for o in bed["ops"] if o[0] == "fillText"]
    nozzle_labels = [o[1] for o in nozzle["ops"] if o[0] == "fillText"]
    assert bed_labels and set(bed_labels) == {"56°"}, bed_labels
    assert nozzle_labels and set(nozzle_labels) == {"212°"}, nozzle_labels
    assert _rounded(_sparkline_ys(bed["ops"])) == _rounded([_spark_y(55, 120), _spark_y(56, 120)]), bed["ops"]
    assert _rounded(_sparkline_ys(nozzle["ops"])) == _rounded([_spark_y(210, 310), _spark_y(212, 310)]), nozzle["ops"]
    ints = [o for o in out if isinstance(o, int)]
    assert ints == [0, 0], ints


def test_a_new_run_id_restarts_the_picture_and_a_renamed_job_does_not():
    if _no_node():
        return
    steps = [_good(_page(run_id="run-a", last=_at("T1"))), _snap("fw-pic"), _run("_fwNozzles.push(60)"),
             _good(_page(run_id="run-a", last=_at("T2"))), _snap("fw-pic"), _value("_fwNozzles.length"),
             _good(_page(run_id="run-a", job_name="renamed.3mf", last=_at("T2", job_name="renamed.3mf"))),
             _snap("fw-pic"), _value("_fwNozzles.length"),
             _good(_page(run_id="run-b", last=_at("T2"))), _snap("fw-pic")]
    out = _run_page(steps)
    assert [s["fw-pic"]["srcSets"] for s in _snaps(out, "fw-pic")] == [1, 2, 2, 3]
    assert [o for o in out if isinstance(o, int)] == [1, 1]


def test_the_panel_opens_with_the_print_folds_by_header_and_holds_a_manual_fold_until_the_state_changes():
    if _no_node():
        return
    section = "hudToggle(document.querySelector('.hdr'),'fw-sec-trend')"
    steps = [_run("update({gcode_state: 'RUNNING'})"), _snap("fw-body"),
             _run("fwToggle(document.querySelector('.hp-hdr'))"), _snap("fw-body"),
             _run("update({gcode_state: 'RUNNING'})"), _snap("fw-body"),
             _run("update({gcode_state: 'FAILED'})"), _snap("fw-body"),
             _run(section), _snap("fw-sec-trend"), _run(section), _snap("fw-sec-trend"),
             _run("update({gcode_state: 'IDLE', nozzles: [{id: 0, temp: 210, target: 220}, "
                  "{id: 1, temp: 95, target: 0}]})"), _snap("nozzles")]
    out = _run_page(steps)
    assert [s["fw-body"]["collapsed"] for s in _snaps(out, "fw-body")] == [False, True, True, False]
    assert [s["fw-sec-trend"]["collapsed"] for s in _snaps(out, "fw-sec-trend")] == [True, False]
    html = _snaps(out, "nozzles")[0]["nozzles"]["html"]
    assert "Right Nozzle" in html and "Left Nozzle" in html, html


def test_the_picture_address_carries_the_judged_time_and_it_shows_again_after_it_was_hidden_or_failed():
    if _no_node():
        return
    steps = [_good(_page(last=None)), _snap("fw-sec-picture"),
             _good(_page(last=_at("2027-01-02T10:00:00+00:00"))), _snap("fw-sec-picture", "fw-pic"),
             _run("document.getElementById('fw-pic').style.display='none'"),
             _good(_page(last=_at("2027-01-02T11:00:00+00:00"))), _snap("fw-pic")]
    out = _run_page(steps)
    hidden_out, shown_out = _snaps(out, "fw-sec-picture")
    shown = _snaps(out, "fw-pic")[0]
    failed_again = _snaps(out, "fw-pic")[1]
    assert hidden_out["fw-sec-picture"]["hidden"] and not shown_out["fw-sec-picture"]["hidden"], (hidden_out, shown_out)
    assert shown["fw-pic"]["src"].startswith("/failure_picture?at="), shown["fw-pic"]["src"]
    assert shown["fw-pic"]["src"].split("at=")[1] == "2027-01-02T10%3A00%3A00%2B00%3A00", shown["fw-pic"]
    assert failed_again["fw-pic"]["display"] == "" and failed_again["fw-pic"]["srcSets"] == 2, failed_again["fw-pic"]
    assert "onerror=\"this.style.display='none'\"" in mjpeg_server._HTML_PAGE, "a load error hides the picture"


def test_past_carries_its_time_and_the_picture_click_wides_brings_into_view_and_a_second_click_shrinks():
    if _no_node():
        return
    steps = [_good(_page(last=_at("2027-01-02T10:00:00+00:00", past=True))), _snap("fw-past"),
             _value("new Date('2027-01-02T10:00:00+00:00').toLocaleTimeString()"),
             _run("fwWideToggle(document.getElementById('fw-pic'))"), _snap("fw-panel", "fw-pic"),
             _run("fwWideToggle(document.getElementById('fw-pic'))"), _snap("fw-panel", "fw-pic")]
    out = _run_page(steps)
    past, clock_text = _snaps(out, "fw-past")[0]["fw-past"]["text"], [o for o in out if isinstance(o, str)][0]
    assert past.startswith("PAST") and "example.3mf" in past and clock_text in past, (past, clock_text)
    wide_on, wide_off = _snaps(out, "fw-panel")
    assert wide_on["fw-panel"]["wide"], wide_on["fw-panel"]
    assert not wide_off["fw-panel"]["wide"], wide_off["fw-panel"]
    assert "#fw-panel.hp-wide .fw-pic{max-height:calc(100vh - 200px)}" in mjpeg_server._HTML_PAGE


def test_the_trend_has_gaps_where_nothing_was_judged_and_one_point_between_gaps_is_still_seen():
    if _no_node():
        return
    rows = [[1.0, 0.3, 0.3], [2.0, None, None], [3.0, 0.5, 0.5], [4.0, None, None], [5.0, 0.4, 0.4]]
    steps = [_good(_page(history=rows)), _snap("fw-trend")]
    (trend,) = _snaps(_run_page(steps), "fw-trend")
    green = [p for c, p in _strokes(trend["fw-trend"]["ops"]) if c == "#60d080"][0]
    xs = [x for _op, x, _y2 in green]
    judged_x = [i * W_ / 4 for i in (0, 2, 4)]
    for x in judged_x:
        assert any(abs(px - x) < 3 for px in xs), (x, green)
    for i in range(0, len(green) - 1):
        if green[i + 1][0] == "lineTo":
            assert abs(green[i + 1][1] - green[i][1]) <= 4, ("a line across a gap", green)


def test_the_trend_draws_lift_not_score_with_connected_segments_and_thresholds_in_their_own_colours():
    if _no_node():
        return
    steps = [_good(_page(history=[[1.0, 0.2, 0.9], [2.0, 0.2, 0.9], [3.0, 1.6, 0.9]])), _snap("fw-trend")]
    (trend,) = _snaps(_run_page(steps), "fw-trend")
    strokes = _strokes(trend["fw-trend"]["ops"])
    green = [p for c, p in strokes if c == "#60d080"][0]
    ys = {round(y, 2) for _op, _x, y in green}
    assert round(_y(0.2, 1.6), 2) in ys and round(_y(0.9, 1.6), 2) not in ys, ys
    assert sum(1 for op, _x, _y2 in green if op == "lineTo") == 2, green
    top = 1.6
    amber = [p for c, p in strokes if c == "rgba(255,204,64,.6)"][0]
    red = [p for c, p in strokes if c == "rgba(255,80,80,.6)"][0]
    assert abs(amber[0][2] - _y(0.38, top)) < 0.01 and abs(amber[1][2] - _y(0.38, top)) < 0.01, amber
    assert abs(red[0][2] - _y(0.78, top)) < 0.01 and abs(red[1][2] - _y(0.78, top)) < 0.01, red
    assert amber[0][1] == 0 and amber[1][1] == W_, amber


def test_the_trend_top_is_at_least_one_and_the_thresholds_sit_at_exactly_0_38_and_0_78():
    if _no_node():
        return
    steps = [_good(_page(history=[[1.0, 0.2, 0.2]])), _snap("fw-trend")]
    (trend,) = _snaps(_run_page(steps), "fw-trend")
    strokes = _strokes(trend["fw-trend"]["ops"])
    amber = [p for c, p in strokes if c == "rgba(255,204,64,.6)"][0]
    red = [p for c, p in strokes if c == "rgba(255,80,80,.6)"][0]
    assert abs(amber[0][2] - _y(0.38, 1.0)) < 0.01 and abs(red[0][2] - _y(0.78, 1.0)) < 0.01, (amber, red)


def test_detector_rows_show_plain_names_unknown_names_as_their_own_text_and_lift_age_detail_and_status():
    if _no_node():
        return
    steps = [_good(_page(printer_detectors={"spaghetti_detector": "on, low", "air_print_detect": "off",
                                            "mystery_detector": "on"},
                         lift=0.456, frame_age_s=12.34, detail="Plate 2 of 3")),
             _snap("fw-detectors", "fw-lift", "fw-age", "fw-detail"),
             _good(_page(printer_detectors=None, lift=None, frame_age_s=None)), _snap("fw-lift", "fw-age"),
             _run("update({gcode_state: 'RUNNING', current_layer: 12, total_layers: 100, ams_humidity_index: 1})"),
             _snap("fw-status")]
    out = _run_page(steps)
    first, missing = _snaps(out, "fw-detectors")[0], _snaps(out, "fw-lift")[-1]
    assert first["fw-detectors"]["rows"] == [["Spaghetti", "on, low"], ["Air print (old)", "off"],
                                             ["mystery_detector", "on"]], first
    assert first["fw-lift"]["text"] == "0.46" and first["fw-age"]["text"] == "12 s ago", first
    assert first["fw-detail"]["text"] == "Plate 2 of 3", first
    assert missing["fw-lift"]["text"] == "—" and missing["fw-age"]["text"] == "—", missing
    (status,) = _snaps(out, "fw-status")
    assert status["fw-status"]["text"] == "RUNNING  Layer 12/100  AMS WET", status
    assert not any("%" in first[k]["text"] for k in first), first


def test_the_status_line_drops_non_numbers_keeps_hostile_state_as_text_and_maps_humidity():
    if _no_node():
        return
    steps = [_run("update({gcode_state: 'RUNNING', current_layer: 'abc', total_layers: 100, ams_humidity_index: 'x'})"),
             _snap("fw-status"),
             _run("update({gcode_state: '<b>x</b>', current_layer: 3, total_layers: 9})"), _snap("fw-status")]
    for hum in (1, 2, 3, 4, 5, 0, None):
        steps += [_run(f"update({{gcode_state: 'IDLE', ams_humidity_index: {json.dumps(hum)}}})"),
                  _snap("fw-status")]
    out = _run_page(steps)
    texts = [s["fw-status"]["text"] for s in _snaps(out, "fw-status")]
    assert texts[0] == "RUNNING", texts
    assert texts[1] == "<b>x</b>  Layer 3/9", texts
    assert texts[2:] == ["IDLE  AMS WET", "IDLE  AMS WET", "IDLE  AMS Damp", "IDLE  AMS Dry", "IDLE  AMS Dry",
                         "IDLE", "IDLE"], texts[2:]


def test_job_state_is_asked_at_most_once_in_8_seconds():
    if _no_node():
        return
    steps = [_value("jobFetches"), _poll({"status": 200, "body": _page()}), _value("jobFetches"),
             _poll({"status": 200, "body": _page()}, advance_ms=1000), _value("jobFetches"),
             _poll({"status": 200, "body": _page()}, advance_ms=8000), _value("jobFetches")]
    before, after_first, after_short, after_eight = [o for o in _run_page(steps) if isinstance(o, int)]
    assert after_first == before + 1 and after_short == after_first, (before, after_first, after_short)
    assert after_eight == after_short + 1, after_eight


def _spark_y(value, maximum, h=48):
    """The y of a sparkline point for a value on a 0..maximum scale, as the page draws it."""
    return h - value / maximum * (h - 4) - 2


def _rounded(values):
    return [round(v, 2) for v in values]


def _sparkline_ys(ops):
    return [y for _op, _x, y in _strokes(ops)[-1][1]]


def _scrolls(ops):
    return [o for o in ops if o == ["scrollIntoView"]]


def test_a_picture_click_scrolls_into_view_only_after_the_width_has_settled_and_a_second_click_cancels_it():
    if _no_node():
        return
    click = "fwWideToggle(document.getElementById('fw-pic'))"
    base = [_good(_page(last=_at("2027-01-02T10:00:00+00:00"))), _run(click), _snap("fw-pic")]
    at_click, after_end, after_timer = _snaps(_run_page(base + [
        {"op": "transitionend"}, _snap("fw-pic"), {"op": "timers"}, _snap("fw-pic")]), "fw-pic")
    assert _scrolls(at_click["fw-pic"]["ops"]) == [], "no scroll at the click"
    assert len(_scrolls(after_end["fw-pic"]["ops"])) == 1, "scroll at the end of the width transition"
    assert len(_scrolls(after_timer["fw-pic"]["ops"])) == 1, "the pending timer must not scroll again"
    (no_transition,) = _snaps(_run_page(base + [{"op": "timers"}, _snap("fw-pic")]), "fw-pic")[-1:]
    assert len(_scrolls(no_transition["fw-pic"]["ops"])) == 1, "the timer scrolls when there is no transition"
    (cancelled,) = _snaps(_run_page([_good(_page(last=_at("T1"))), _run(click), _run(click),
                                     {"op": "transitionend"}, {"op": "timers"}, _snap("fw-pic")]), "fw-pic")[-1:]
    assert _scrolls(cancelled["fw-pic"]["ops"]) == [], "a second click before the settle must not scroll"


def test_past_is_written_only_for_a_picture_from_an_earlier_print():
    if _no_node():
        return
    steps = [_good(_page(last=_at("2027-01-02T10:00:00+00:00", past=True, job_name="old.3mf"))), _snap("fw-past"),
             _good(_page(last=_at("2027-01-02T11:00:00+00:00", past=False))), _snap("fw-past"),
             _good(_page(last=_at("2027-01-02T12:00:00+00:00", past=True, job_name="older.3mf"))), _snap("fw-past")]
    first, second, third = [s["fw-past"]["text"] for s in _snaps(_run_page(steps), "fw-past")]
    assert first.startswith("PAST") and "old.3mf" in first, first
    assert second == "", second
    assert third.startswith("PAST") and "older.3mf" in third, third


def test_the_detector_rows_are_replaced_on_each_answer_and_never_added_to():
    if _no_node():
        return
    same = {"spaghetti_detector": "on, low", "air_print_detect": "off"}
    steps = [_good(_page(printer_detectors=same)), _snap("fw-detectors"),
             _good(_page(printer_detectors=same)), _snap("fw-detectors"),
             _good(_page(printer_detectors={"air_print_detect": "on"})), _snap("fw-detectors")]
    counts = [len(s["fw-detectors"]["rows"]) for s in _snaps(_run_page(steps), "fw-detectors")]
    assert counts == [2, 2, 1], counts


def test_no_answer_empties_the_reason_and_detail_left_by_an_earlier_state():
    if _no_node():
        return
    steps = [_good(_page(state="not_watching", reason="detector_down", detail="no answer from the detector")),
             _snap("fw-reason"), _poll({"fail": True}), _poll({"fail": True}), _poll({"fail": True}),
             _snap("fw-word", "fw-reason", "fw-detail")]
    before, after = _snaps(_run_page(steps), "fw-reason")
    assert before["fw-reason"]["text"] == "the detector does not answer", before
    assert after["fw-word"]["text"] == "NO ANSWER", after
    assert after["fw-reason"]["text"] == "" and after["fw-detail"]["text"] == "", after


DETECTOR_NAMES = {"spaghetti_detector": "Spaghetti", "buildplate_marker_detector": "Plate marker",
                  "airprinting_detector": "Air printing", "purgechutepileup_detector": "Purge chute",
                  "nozzleclumping_detector": "Nozzle clump", "nozzle_blob_detect": "Blob (old)",
                  "air_print_detect": "Air print (old)"}


def test_all_seven_detector_keys_read_their_own_plain_name_and_their_own_text():
    if _no_node():
        return
    texts = {k: ("off" if i % 2 else "on, low") for i, k in enumerate(DETECTOR_NAMES)}
    steps = [_good(_page(printer_detectors=texts)), _snap("fw-detectors")]
    (got,) = _snaps(_run_page(steps), "fw-detectors")
    assert got["fw-detectors"]["rows"] == [[DETECTOR_NAMES[k], texts[k]] for k in DETECTOR_NAMES], got


def test_a_detector_that_is_on_with_no_sensitivity_reads_on_through_the_route():
    settings = {"nozzle_blob_detect": {"enabled": True, "supported": True},
                "spaghetti_detector": {"enabled": True, "sensitivity": None, "supported": True}}
    with _served(watch=_watch(), settings=settings) as srv:
        _, _, body = _get(srv, "/job_state")
    assert json.loads(body)["printer_detectors"] == {"nozzle_blob_detect": "on", "spaghetti_detector": "on"}


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
