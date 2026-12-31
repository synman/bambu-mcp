"""The plate check, the gate on a print start, the confirmed replies and the closing hook.

A fake printer and a fake camera stand in for the real ones. Nothing touches a printer or the network.

Run directly (no pytest needed):  .venv/bin/python3 test_plate_check.py
"""

import importlib.util
import io
import json
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from camera import plate_view  # noqa: E402
from tools import _guards, files, plate_check as pc, print_control  # noqa: E402

_spec = importlib.util.spec_from_file_location("closing_check", ROOT / "hooks" / "closing_check.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

FIT = plate_view.view("Bambu Lab H2D")
W, D = 350.0, 320.0
EVERY = pc._cells((0, 0, W, D), W, D)
CENTRE = (125, 110, 225, 210)
FRONT_LEFT = (26, 28, 166, 196)


class Printer:
    def __init__(self, model="h2d", state="FINISH", light=True, lights_up=True):
        self.config = types.SimpleNamespace(printer_model=types.SimpleNamespace(value=model))
        self.printer_state = types.SimpleNamespace(gcode_state=state, spools=[])
        self.active_job_info = types.SimpleNamespace(subtask_name="old", wall_start_time=1.0)
        self._light, self._lights_up, self.sent, self.after = light, lights_up, [], None

    @property
    def light_state(self):
        return self._light

    @light_state.setter
    def light_state(self, on):
        self.sent.append(("light", on))
        self._light = on and self._lights_up

    def _go(self, what):
        self.sent.append(what)
        if self.after:
            self.printer_state.gcode_state = self.after

    def print_3mf_file(self, **kw):
        self._go("print")

    def pause_printing(self):
        self._go("pause")

    def resume_printing(self):
        self._go("resume")

    def stop_printing(self):
        self._go("stop")


class World:
    """One printer P behind the real tools, a camera that always answers, and no waiting."""

    def __init__(self, printer, picture=(1680, 1080), box=CENTRE, during=None):
        self.p, self.picture, self.box, self.during, self.shots, self.now = printer, picture, box, during, 0, 1000.0

    def __enter__(self):
        import bpm.bambuproject as bp
        self.bp, self.saved = bp, (pc.session_manager.get_printer, pc.source.capture, bp.get_project_info, pc.time,
                                   _guards.time)
        pc.session_manager.get_printer = lambda name: self.p if name == "P" else None
        pc.source.capture = self._capture
        bp.get_project_info = lambda path, p, plate_num=1: types.SimpleNamespace(metadata={"map": {"bbox_all": self.box}})
        pc.time = _guards.time = types.SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep)
        pc._looks.clear()
        return self

    def __exit__(self, *exc):
        (pc.session_manager.get_printer, pc.source.capture, self.bp.get_project_info, pc.time, _guards.time) = self.saved
        pc._looks.clear()

    def _sleep(self, s):
        self.now += s

    def _capture(self, name, frames, bursts, facts):
        self.shots += 1
        if self.during:
            self.during(self.p)
        return {"photo": "a.png", "url": "http://x/a.png", "width": self.picture[0], "height": self.picture[1]}

    def start(self, plate_clear="camera"):
        return files.print_file("P", "/x.gcode.3mf", use_ams=False, user_permission=True, plate_clear=plate_clear)


# the look

def test_a_dark_plate_is_never_photographed_as_a_check():
    with World(Printer(light=False)) as w:
        got = pc.check_plate("P")
        assert "dark picture proves nothing" in got["error"] and w.shots == 0 and w.p.sent == []
        got = pc.check_plate("P", user_permission=True)
        assert got["light_turned_on"] is True and w.p.sent == [("light", True)] and w.shots == 1


def test_a_light_that_does_not_come_on_is_no_check():
    with World(Printer(light=False, lights_up=False)) as w:
        assert "has not reported it on" in pc.check_plate("P", user_permission=True)["error"]
        assert w.shots == 0 and "No plate check counts" in w.start()["error"]


def test_a_busy_plate_is_not_checked():
    for state in pc.ACTIVE:
        with World(Printer(state=state)) as w:
            assert state in pc.check_plate("P")["error"] and w.shots == 0


def test_a_change_during_the_picture_voids_it():
    def dark(p):
        p._light = False

    def begins(p):
        p.printer_state.gcode_state = "PREPARE"

    def other_job(p):
        p.active_job_info.wall_start_time = 2.0

    for during in (dark, begins, other_job):
        with World(Printer(), during=during):
            assert "does not count" in pc.check_plate("P")["error"], during
            assert not pc._looks.get("P"), during


def test_bad_arguments_and_no_printer():
    with World(Printer()):
        for bad in (-1, 401, True, "60", float("nan")):
            assert "bed_z is a height" in pc.check_plate("P", bed_z=bad)["error"], bad
        assert "not connected" in pc.check_plate("Q")["error"]


def test_what_the_lens_misses_is_named_with_the_bed_height_that_shows_it():
    with World(Printer()):
        first = pc.check_plate("P")
        assert "front left" in first["not_seen"] and 70 < first["seen_percent"] < 90, first
        assert "If your job prints there: Ask the user for one bed move, to Z 30" in first["next"], first
        second = pc.check_plate("P", bed_z=30)
        assert second["seen_percent"] > 97 > first["seen_percent"], second


def test_a_higher_bed_shows_more_and_the_thing_before_the_lens_counts():
    share = [len(pc._in_view(FIT, EVERY, (z,))) for z in (150, 120, 90, 60, 30)]
    assert share == sorted(share) and share[0] < share[-1], share
    assert not FIT.shows(5, 315, 99.05) and FIT.shows(5, 315, 60)       # back left: behind it, then above it
    assert not FIT.shows(5, 5, 99.05) and FIT.shows(175, 160, 99.05)    # front left: below the picture


def test_a_camera_that_was_never_measured_says_so():
    for printer, picture in ((Printer("a1"), (1680, 1080)), (Printer(), (1280, 720))):
        with World(printer, picture) as w:
            got = pc.check_plate("P")
            assert got["not_seen"] is None and got["seen_percent"] is None and "never measured" in got["next"], got
            w.p.after = "PREPARE"
            assert w.start()["started"] is True


def test_an_a1_look_says_which_way_the_picture_faces():
    with World(Printer("a1"), (1680, 1080)):
        assert "the left of the picture is the front of the bed" in pc.check_plate("P")["next"]
    with World(Printer("a1_mini"), (1680, 1080)):
        got = pc.check_plate("P")["next"]
        assert "is the front of the bed" not in got and "until you have checked" in got, got
    with World(Printer()):
        assert "of the picture is" not in pc.check_plate("P")["next"]


# the gate

def test_print_file_refuses_until_somebody_said_the_plate_is_clear():
    with World(Printer()) as w:
        for word in ("", "yes", "Camera"):
            assert "Nobody has said the plate is clear" in w.start(word)["error"], word
        assert "No plate check counts" in w.start()["error"] and w.p.sent == []


def test_a_look_opens_the_gate_once():
    with World(Printer()) as w:
        pc.check_plate("P")
        w.p.after = "RUNNING"
        assert w.start()["started"] is True and w.p.sent == ["print"]
        w.p.printer_state.gcode_state = "FINISH"
        assert "No plate check counts" in w.start()["error"] and w.p.sent == ["print"]


def test_an_old_look_or_a_job_started_elsewhere_closes_it():
    with World(Printer()) as w:
        pc.check_plate("P")
        w.now += pc.GOOD_FOR_S + 1
        assert "No plate check counts" in w.start()["error"]
        pc.check_plate("P")
        w.p.active_job_info = types.SimpleNamespace(subtask_name="other", wall_start_time=9.0)
        assert "No plate check counts" in w.start()["error"] and w.p.sent == []


def test_a_job_over_an_unseen_part_is_refused_until_a_look_shows_it():
    with World(Printer(), box=FRONT_LEFT) as w:
        pc.check_plate("P")
        got = w.start()["error"]
        assert "has not seen all of the plate under this job" in got and "front left" in got and "Z 30" in got, got
        assert w.p.sent == []
        pc.check_plate("P", bed_z=30)
        assert w.start().get("success") is True


def test_an_unreadable_job_size_is_judged_as_the_whole_plate():
    with World(Printer(), box=None) as w:
        pc.check_plate("P")
        assert "size of this job could not be read" in w.start()["error"]


def test_the_users_own_word_opens_it():
    with World(Printer()) as w:
        assert w.start("user").get("success") is True and w.shots == 0


def test_the_rest_route_has_the_same_gate():
    import api_server
    app = api_server._build_app()
    with World(Printer()) as w:
        w.p.print_3mf_file = lambda *a, **k: w.p.sent.append("print")
        url = "/api/print_3mf?printer=P&filename=/x.gcode.3mf&platenum=1&use_ams=false"
        r = app.test_client().post(url)
        assert r.status_code == 409 and "Nobody has said" in r.get_json()["reason"], r.data
        assert app.test_client().post(url + "&plate_clear=camera").status_code == 409 and w.p.sent == []
        pc.check_plate("P")
        assert app.test_client().post(url + "&plate_clear=camera").status_code == 200 and w.p.sent == ["print"]
        assert app.test_client().post(url + "&plate_clear=camera").status_code == 409 and w.p.sent == ["print"]


# sent or confirmed

def test_a_print_that_does_not_start_says_so():
    with World(Printer()) as w:
        got = w.start("user")
        assert got["success"] is True and got["started"] is False and got["printer_reports"] == "FINISH", got


def test_pause_resume_and_stop_say_what_the_printer_reported():
    for tool, before, after in ((print_control.pause_print, "RUNNING", "PAUSE"),
                                (print_control.resume_print, "PAUSE", "RUNNING"),
                                (print_control.stop_print, "RUNNING", "FAILED")):
        with World(Printer(state=before)) as w:
            assert f"NOT confirmed: after 15 s it still reports {before}" in tool("P", user_permission=True)
            w.p.after = after
            assert tool("P", user_permission=True).endswith(f"Confirmed: it reports {after}.")


# the closing hook

ASKS = ("Take a look at the plate and tell me.", "Please check the bed first.", "The print is done. Look at the plate.",
        "Before I start, you can inspect your build plate.", "**Next:** make sure the plate is clear.")
HIDES = ("The camera can\u2019t see the front left corner.", "The plate looks clear. The front left corner is hidden from the camera.")
FINE = ("I looked at the plate and it is clear.", "I check the plate myself when the timer fires.",
        "The camera can't see the front left corner. May I raise the bed to Z 30 to look?",
        "I will look at the plate at noon.", "I can't see the log file.", "The tiles are printing.",
        "Before I look at the plate, the job must end.", "check_plate can't see the corner at this height, so I need one bed move.")


def _stop(message, used=True, **more):
    with tempfile.TemporaryDirectory() as d:
        log = Path(d) / "t.jsonl"
        log.write_text('{"name": "mcp__plugin_bambu-mcp_bambu-mcp__get_snapshot"}' if used else '{"name": "Bash"}')
        out = io.StringIO()
        event = {"last_assistant_message": message, "transcript_path": str(log), **more}
        assert hook.main(io.StringIO(json.dumps(event)), out) == 0
        return json.loads(out.getvalue()) if out.getvalue() else {}


def test_the_hook_stops_a_handed_over_look_and_a_bare_limit():
    for text in ASKS:
        assert _stop(text).get("reason") == hook.ASKED, text
    for text in HIDES:
        assert _stop(text).get("reason") == hook.HIDDEN, text


def test_the_hook_leaves_the_rest_alone():
    for text in FINE:
        assert _stop(text) == {}, text


def test_the_hook_speaks_once_and_only_in_a_printer_session():
    assert _stop(ASKS[0], stop_hook_active=True) == {} and _stop(ASKS[0], used=False) == {}


def test_a_fault_in_the_hook_lets_the_turn_end():
    for raw in ("", "[]", "{", json.dumps({"last_assistant_message": ASKS[0]}),
                json.dumps({"last_assistant_message": ASKS[0], "transcript_path": "/no/such/file"})):
        out = io.StringIO()
        assert hook.main(io.StringIO(raw), out) == 0 and out.getvalue() == "", raw


def test_the_hook_file_is_wired():
    stop = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]["Stop"][0]["hooks"][0]
    assert stop["args"] == ["${CLAUDE_PLUGIN_ROOT}/hooks/closing_check.py"] and stop["timeout"] == 5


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
