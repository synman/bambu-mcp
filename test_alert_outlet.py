"""Tests for alert_outlet.py: loading, the state table, the look, the tap, stop and the fuzz invariants.

Each test writes its plug-ins into a temp folder and points HOME at another temp folder. Nothing touches a printer.
Run directly with no pytest: .venv/bin/python3 test_alert_outlet.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
import sys
import tempfile
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import alert_outlet as AO  # noqa: E402
import notifications as N  # noqa: E402
import session_manager as SM  # noqa: E402
from bpm.bambuproject import ActiveJobInfo  # noqa: E402
from bpm.bambustate import BambuState  # noqa: E402

# What the plug-ins import: records every call, raises and blocks on request.
REC = types.ModuleType("alert_test_rec")
REC.cv = threading.Condition()  # every recorded call notifies it: waits are on this event, not on a sleep
sys.modules["alert_test_rec"] = REC

PLUGIN = '''
import alert_test_rec as R
R.hit("import")
if R.broken:
    raise ImportError("broken on purpose")
API_VERSION = 1


class Plugin:
    def start(self):
        R.hit("start")

    def on_alert(self, alert):
        R.hit("on_alert", alert.get("n", alert["type"]))

    def tick(self):
        R.hit("tick")

    def health(self):
        R.hit("health")
        return R.health_value

    def stop(self):
        R.hit("stop")


def create(host):
    R.hit("create")
    return Plugin()
'''

MUTATOR = '''
import alert_test_rec as R
API_VERSION = 1


class Plugin:
    def start(self):
        pass

    def on_alert(self, alert):
        R.hit("seen", alert["type"])
        alert["type"] = "changed"

    def tick(self):
        pass

    def health(self):
        return {}

    def stop(self):
        pass


def create(host):
    return Plugin()
'''


def _reset() -> None:
    REC.calls, REC.outcomes, REC.raises = [], [], {}
    REC.health_value, REC.broken, REC.hook = {"ok": 1}, False, None


def _hit(what: str, *args) -> None:
    raised = REC.raises.get(what)
    with REC.cv:
        REC.calls.append((what, threading.get_ident(), args))
        REC.outcomes.append((what, raised is not None))
        REC.cv.notify_all()
    if REC.hook is not None:
        REC.hook(what)
    if raised is not None:
        raise raised


REC.hit = _hit
_reset()


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Grab(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.levels: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())
        self.levels.append(record.levelname)


@contextmanager
def _logs():
    grab = _Grab()
    logger = logging.getLogger("bambu_mcp.alert_outlet")
    logger.addHandler(grab)
    try:
        yield grab
    finally:
        logger.removeHandler(grab)


def _plugin(root: Path, name: str, body: str = PLUGIN) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_text(body)
    return folder


@contextmanager
def _env():
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as root:
        saved = dict(os.environ)
        os.environ["HOME"] = home
        os.environ[AO.ENV] = ""
        _reset()
        try:
            yield Path(root)
        finally:
            AO.stop()
            os.environ.clear()
            os.environ.update(saved)
            for key in [k for k in sys.modules if k.startswith(AO._PREFIX)]:
                del sys.modules[key]


def _alert(n: int) -> dict:
    return {"type": "job_failed", "n": n}


def _names(what: str) -> list:
    return [args[0] for name, _, args in REC.calls if name == what]


def _count(what: str) -> int:
    return sum(1 for name, _, _ in REC.calls if name == what)


def _wait_for(pred, limit: float = 5.0) -> bool:
    """Wait until pred holds. pred runs under REC.cv and must only read REC or plain values."""
    with REC.cv:
        return REC.cv.wait_for(pred, limit)


def _loaded(root: Path, name: str, clock: FakeClock | None = None) -> AO.Runner:
    """A Runner that has loaded and taken its first tick, driven by hand."""
    clock = clock or FakeClock()
    runner = AO.Runner(_plugin(root, name), clock=clock)
    runner.step(0.0)
    runner.step(0.0)
    REC.calls.clear()
    return runner


def test_empty_setting_adds_nothing():
    with _env():
        AO.start()
        assert AO.health() == [] and AO._runners == []
        assert N.notifications._tap is None
        assert not [t for t in threading.enumerate() if t.name.startswith("alert-plugin-")]


def test_second_start_does_nothing():
    with _env() as root:
        os.environ[AO.ENV] = str(_plugin(root, "solo"))
        AO.start()
        first = list(AO._runners)
        AO.start()
        assert len(first) == 1 and AO._runners == first


def test_path_not_absolute_is_not_loaded():
    runner = AO.Runner(Path("relative_plugin"))
    runner.step(0.0)
    assert runner.row()["state"] == "not_loaded"
    assert "not absolute" in runner.last_error["error"]


def test_missing_folder_is_not_loaded_then_loads_when_it_appears():
    with _env() as root:
        runner = AO.Runner(root / "late", clock=FakeClock())
        runner.step(0.0)
        assert runner.row()["state"] == "not_loaded" and runner.next_load == AO.RETRY_S
        assert runner.last_error["what"] == "load"
        _plugin(root, "late")
        runner.step(AO.RETRY_S - 1)
        assert runner.row()["state"] == "not_loaded"
        runner.step(AO.RETRY_S)
        assert runner.row()["state"] == "running"


def test_bad_name_import_error_api_version_and_raising_create_or_start_are_not_loaded():
    with _env() as root:
        cases = {
            "Bad-Name": PLUGIN,
            "endsnl\n": PLUGIN,
            "import_fails": 'raise RuntimeError("no")\n',
            "wrong_api": PLUGIN.replace("API_VERSION = 1", "API_VERSION = 2"),
            "create_fails": PLUGIN.replace("def create(host):", "def create(host):\n    raise OSError('x')"),
            "start_fails": PLUGIN.replace('R.hit("start")', "raise ValueError('y')"),
        }
        for name, body in cases.items():
            runner = AO.Runner(_plugin(root, name, body), clock=FakeClock())
            runner.step(0.0)
            assert runner.row()["state"] == "not_loaded", repr(name)
            assert runner.last_error["what"] == "load" and runner.plugin is None, repr(name)
            assert not [k for k in sys.modules if k.startswith(AO._PREFIX + name)], repr(name)


def test_api_version_true_is_refused():
    with _env() as root:
        body = PLUGIN.replace("API_VERSION = 1", "API_VERSION = True")
        runner = AO.Runner(_plugin(root, "apiflag", body), clock=FakeClock())
        runner.step(0.0)
        assert not runner.loaded and runner.row()["state"] == "not_loaded"
        assert "API_VERSION" in runner.last_error["error"]


def test_second_folder_with_a_taken_name_never_loads():
    with _env() as root:
        os.environ[AO.ENV] = f"{_plugin(root / 'a', 'dup')}:{_plugin(root / 'b', 'dup')}"
        AO.start()
        assert _wait_for(lambda: _count("create") == 1)
        second = AO.health()[1]
        assert second["state"] == "not_loaded" and "taken" in second["last_error"]["error"]
        assert _count("create") == 1


def test_a_rejected_runner_is_never_tried_again():
    with _env() as root:
        runner = AO.Runner(_plugin(root, "refused"), clock=FakeClock())
        runner.reject("name is taken")
        runner.step(10 * AO.RETRY_S)
        assert not REC.calls and runner.row()["state"] == "not_loaded"


def test_loaded_plugin_is_running_and_first_tick_is_due_at_once():
    with _env() as root:
        runner = AO.Runner(_plugin(root, "one"), clock=FakeClock())
        runner.step(0.0)
        assert runner.row()["state"] == "running" and runner.loaded
        runner.step(0.0)
        assert _count("tick") == 1 and runner.next_tick == AO.TICK_S


def test_offer_queues_and_drops_the_oldest_at_queue_max():
    with _env() as root:
        runner = AO.Runner(root / "none", clock=FakeClock())
        for n in range(AO.QUEUE_MAX + 3):
            runner.offer(_alert(n))
        row = runner.row()
        assert row["queued"] == AO.QUEUE_MAX and row["dropped"] == 3
        assert runner.queue[0]["n"] == 3


def test_alerts_wait_while_not_loaded_and_go_in_order_once_loaded():
    with _env() as root:
        clock = FakeClock()
        runner = AO.Runner(root / "later", clock=clock)
        runner.step(0.0)
        runner.offer(_alert(1))
        runner.offer(_alert(2))
        _plugin(root, "later")
        clock.t = AO.RETRY_S
        for _ in range(3):
            runner.step(clock.t)
        assert _names("on_alert") == [1, 2]


def test_alert_then_tick_in_the_same_step_when_the_queue_empties():
    with _env() as root:
        runner = _loaded(root, "pair")
        runner.offer(_alert(7))
        runner.step(0.0)
        assert [c[0] for c in REC.calls if c[0] in ("on_alert", "tick")] == ["on_alert", "tick"]


def test_due_tick_is_not_put_off_by_alerts_waiting():
    with _env() as root:
        runner = _loaded(root, "busy")
        runner.next_tick = 0.0
        for n in range(3):
            runner.offer(_alert(n))
        runner.step(0.0)
        assert _names("on_alert") == [0] and _count("tick") == 1
        assert len(runner.queue) == 2


def test_raising_calls_are_logged_not_repeated_and_failing_at_the_limit():
    with _env() as root:
        clock = FakeClock()
        runner = AO.Runner(_plugin(root, "bad"), clock=clock)
        runner.step(0.0)
        REC.raises = {"on_alert": ValueError("boom"), "tick": SystemExit(1)}
        for n in range(AO.FAIL_LIMIT):
            runner.offer(_alert(n))
        for _ in range(AO.FAIL_LIMIT):
            runner.step(0.0)
        assert _names("on_alert") == list(range(AO.FAIL_LIMIT))
        row = runner.row()
        assert row["state"] == "failing" and row["last_error"]["error"] == "SystemExit: 1"
        REC.raises = {}
        clock.t = AO.TICK_S
        runner.step(clock.t)
        row = runner.row()
        assert row["state"] == "running" and row["last_ok"] is not None and runner.failures == 0


def test_plug_in_exits_of_every_kind_are_one_failed_call_and_the_thread_goes_on():
    with _env() as root:
        runner = _loaded(root, "exits")
        for exc in (KeyboardInterrupt(), GeneratorExit(), asyncio.CancelledError()):
            REC.raises = {"on_alert": exc}
            runner.offer(_alert(1))
            runner.step(0.0)
            assert runner.last_error["error"].startswith(type(exc).__name__ + ":")
        assert runner.row()["state"] == "running" and runner.call_started is None


def test_an_exception_whose_text_fails_is_still_recorded_and_the_thread_goes_on():
    class _BadStr(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    class _KiStr(Exception):
        def __str__(self) -> str:
            raise KeyboardInterrupt()

    with _env() as root:
        runner = _loaded(root, "badstr")
        for exc in (_BadStr(), _KiStr()):
            REC.raises = {"on_alert": exc}
            runner.offer(_alert(1))
            runner.step(0.0)  # must return: no exception may leave the step
            assert runner.last_error["error"] == f"{type(exc).__name__}: <unprintable>"


def test_a_slow_str_in_plug_in_code_never_holds_the_condition():
    class _SlowStr(Exception):
        def __str__(self) -> str:
            entered.set()
            gate.wait()
            return "slow"

    entered, gate = threading.Event(), threading.Event()
    with _env() as root:
        REC.raises = {"on_alert": _SlowStr()}
        os.environ[AO.ENV] = str(_plugin(root, "slowstr"))
        AO.start()
        runner = AO._runners[0]
        try:
            AO._offer_all(_alert(1))  # the runner thread now blocks inside __str__
            assert entered.wait(5)
            done: list[bool] = []

            def probe() -> None:
                runner.offer(_alert(2))
                runner.row()
                done.append(True)

            prober = threading.Thread(target=probe, daemon=True)
            prober.start()
            prober.join(2)
            assert done == [True], "offer() or row() waited on plug-in code"
        finally:
            gate.set()
            AO.stop()


def test_error_text_is_cut_at_200_characters():
    with _env() as root:
        runner = _loaded(root, "cut")
        REC.raises = {"on_alert": ValueError("y" * 500)}
        runner.offer(_alert(1))
        runner.step(0.0)
        assert runner.last_error["error"] == "ValueError: " + "y" * 200


def test_bad_health_keeps_the_last_good_one_with_an_error():
    with _env() as root:
        clock = FakeClock()
        runner = _loaded(root, "hbad", clock)
        assert runner.row()["health"] == {"ok": 1}
        deep: dict = {}
        node = deep
        for _ in range(5000):
            node["d"] = {}
            node = node["d"]
        for bad in ([1, 2], {"x": object()}, deep, {"big": "x" * AO.HEALTH_MAX}):
            REC.health_value = bad
            clock.t += AO.TICK_S
            runner.step(clock.t)
            row = runner.row()
            assert row["health"] == {"ok": 1}, type(bad).__name__
            assert row["last_error"]["what"] == "health" and runner.failures == 0


def test_stored_health_is_a_copy_the_plug_in_cannot_change():
    with _env() as root:
        clock = FakeClock()
        runner = _loaded(root, "copyh", clock)
        REC.health_value = {"n": [1]}
        clock.t += AO.TICK_S
        runner.step(clock.t)
        REC.health_value["n"].append(2)
        assert runner.row()["health"] == {"n": [1]}


def test_a_finished_call_is_never_read_as_stuck_later():
    with _env() as root:
        clock = FakeClock()
        runner = _loaded(root, "fin", clock)
        runner.offer(_alert(1))
        runner.offer(_alert(2))
        runner.offer(_alert(3))
        runner.step(0.0)  # on_alert 1 returns; the queue still holds two, so no tick
        assert runner.call_started is None
        clock.t += 1000.0
        assert runner.row()["state"] == "running"
        REC.raises = {"on_alert": ValueError("x")}
        runner.step(0.0)  # on_alert 2 raises; one alert still queued, so no tick
        assert runner.call_started is None
        clock.t += 1000.0
        assert runner.row()["state"] == "running" and runner.failures == 1


def test_one_stuck_call_logs_once_however_many_reads():
    with _env() as root, _logs() as grab:
        clock = FakeClock()
        runner = _loaded(root, "stuckl", clock)

        seen = []

        def hook(what: str) -> None:
            if what == "on_alert":
                clock.t += AO.STUCK_S + 1
                seen.extend(runner.row()["state"] for _ in range(5))

        REC.hook = hook
        for n in (1, 2):
            runner.offer(_alert(n))
            runner.step(0.0)
        assert seen == ["stuck"] * 10
        assert len([line for line in grab.lines if "past" in line]) == 2


def test_a_stuck_call_is_logged_with_no_alert_and_no_reader_and_the_watch_ends_at_stop():
    saved = AO.TICK_S, AO.STUCK_S
    with _env() as root, _logs() as grab:
        release = threading.Event()
        REC.hook = lambda what: release.wait(10) if what == "tick" else None
        AO.TICK_S, AO.STUCK_S = 0.02, 0.05
        try:
            os.environ[AO.ENV] = str(_plugin(root, "hung"))
            AO.start()
            watch = next(t for t in threading.enumerate() if t.name == "alert-plugin-watch")
            end = time.monotonic() + 5
            while not any("past" in line for line in grab.lines) and time.monotonic() < end:
                time.sleep(0.01)
            time.sleep(0.1)
            assert len([line for line in grab.lines if "past" in line]) == 1
        finally:
            release.set()
            AO.stop()
            AO.TICK_S, AO.STUCK_S = saved
        watch.join(5)
        assert not watch.is_alive()


def test_a_load_that_fails_or_is_refused_is_logged_as_an_error_and_a_failed_call_as_a_warning():
    with _env() as root, _logs() as grab:
        AO.Runner(root / "absent", clock=FakeClock()).step(0.0)
        AO.Runner(root / "taken", clock=FakeClock()).reject("name is taken")
        assert grab.levels == ["ERROR", "ERROR"] and "absent" in grab.lines[0] and "taken" in grab.lines[1]
        runner = _loaded(root, "warns")
        REC.raises["on_alert"] = ValueError("x")
        runner.offer(_alert(1))
        runner.step(0.0)
        assert grab.levels[2:] == ["WARNING"]


def test_a_call_inside_the_limit_is_not_stuck():
    with _env() as root:
        clock = FakeClock()
        runner = _loaded(root, "quick", clock)
        seen = []

        def hook(what: str) -> None:
            if what == "on_alert":
                clock.t += AO.STUCK_S
                seen.append(runner.row()["state"])

        REC.hook = hook
        runner.offer(_alert(1))
        runner.step(0.0)
        assert seen == ["running"] and runner.row()["name"] == "quick"


def test_an_idle_step_neither_ticks_nor_spins():
    with _env() as root:
        clock = FakeClock()
        runner = _loaded(root, "idle", clock)
        assert runner.step(1.0) == AO.TICK_S - 1.0 and not REC.calls
        runner.offer(_alert(1))
        runner.offer(_alert(2))
        assert runner.step(1.0) == 0.0


def test_an_alert_waiting_for_a_plug_in_that_cannot_load_does_not_spin_the_thread():
    with _env() as root:
        os.environ[AO.ENV] = str(root / "absent")
        AO.start()
        runner = AO._runners[0]
        end = time.monotonic() + 5
        while runner.last_error is None and time.monotonic() < end:
            time.sleep(0.01)
        steps = []
        real = runner.step
        runner.step = lambda now: steps.append(now) or real(now)
        runner.offer(_alert(1))
        time.sleep(0.3)
        assert len(steps) <= 2 and runner.row()["queued"] == 1


def test_an_idle_thread_waits_between_ticks():
    with _env() as root:
        os.environ[AO.ENV] = str(_plugin(root, "calm"))
        AO.start()
        assert _wait_for(lambda: _count("tick") == 1)
        steps = []
        runner = AO._runners[0]
        real = runner.step
        runner.step = lambda now: steps.append(now) or real(now)
        time.sleep(0.3)
        assert len(steps) <= 2 and _count("tick") == 1


def test_a_stuck_call_is_shown_stuck_then_the_result_decides():
    with _env() as root:
        clock = FakeClock()
        runner = _loaded(root, "slowpoke", clock)
        seen = []

        def hook(what: str) -> None:
            if what == "on_alert":
                clock.t += AO.STUCK_S + 1
                seen.append(runner.row()["state"])

        REC.hook = hook
        runner.offer(_alert(1))
        runner.step(0.0)
        assert seen == ["stuck"] and runner.row()["state"] == "running"


def test_a_step_that_raises_never_ends_the_runner_thread():
    class Boom(AO.Runner):
        def step(self, now: float) -> float:
            if not hasattr(self, "burned"):
                self.burned = True
                raise KeyboardInterrupt()
            seen.set()
            return super().step(now)  # the real step, so halt() reaches the stop path and ends the thread

    seen = threading.Event()
    saved = AO.RETRY_S
    AO.RETRY_S = 0.05  # the guard waits RETRY_S before the next step; a short wait keeps the test quick
    try:
        with _env() as root:
            runner = Boom(root / "boom")
            thread = threading.Thread(target=runner.run, daemon=True)
            thread.start()
            assert seen.wait(5), "the thread ended after a step raised"
            runner.halt()
            thread.join(5)
            assert not thread.is_alive()
    finally:
        AO.RETRY_S = saved


def test_stop_calls_plugin_stop_once_on_its_own_thread_and_nothing_follows():
    with _env() as root:
        os.environ[AO.ENV] = str(_plugin(root, "stopper"))
        AO.start()
        thread = AO._runners[0].thread
        assert _wait_for(lambda: _count("tick") > 0)
        AO.stop()
        names = [c[0] for c in REC.calls]
        assert names.count("stop") == 1 and not thread.is_alive()
        assert not {"on_alert", "tick"} & set(names[names.index("stop") + 1:])
        assert {c[1] for c in REC.calls} == {thread.ident}


def test_every_plugin_call_is_on_one_thread_and_never_two_at_once():
    with _env() as root:
        os.environ[AO.ENV] = str(_plugin(root, "solo_thread"))
        AO.start()
        thread = AO._runners[0].thread
        for n in range(20):
            AO._offer_all(_alert(n))
        assert _wait_for(lambda: len(_names("on_alert")) == 20 and _count("tick") > 0 and _count("health") > 0)
        AO.stop()
        assert {"import", "create", "start", "on_alert", "tick", "health", "stop"} <= {c[0] for c in REC.calls}
        assert {c[1] for c in REC.calls} == {thread.ident}, "a plug-in call ran off the runner thread"
        assert REC.calls[0][0] == "import"


def test_stop_during_on_alert_lets_no_tick_follow():
    with _env() as root:
        runner = _loaded(root, "stopper2")
        runner.next_tick = 0.0
        REC.hook = lambda what: runner.halt() if what == "on_alert" else None
        runner.offer(_alert(1))
        runner.step(0.0)
        assert _names("on_alert") == [1] and _count("tick") == 0


def test_an_alert_offered_after_stop_is_not_queued():
    with _env() as root:
        runner = _loaded(root, "afterstop")
        runner.halt()
        runner.offer(_alert(1))
        assert len(runner.queue) == 0 and runner.row()["dropped"] == 0


def test_stopping_a_runner_that_never_loaded_calls_nothing_and_sets_no_error():
    with _env() as root:
        runner = AO.Runner(_plugin(root, "neverloaded"), clock=FakeClock())
        runner.halt()
        runner.step(0.0)
        assert not REC.calls and runner.last_error is None and runner.stop_done


def test_an_offered_alert_wakes_the_thread_at_once_not_at_the_next_tick():
    with _env() as root:
        os.environ[AO.ENV] = str(_plugin(root, "wake"))
        AO.start()
        assert _wait_for(lambda: _count("tick") == 1)
        AO._offer_all(_alert(1))
        # The next tick is TICK_S (15 s) away, so a 2 s wait can only succeed by the offer waking the thread.
        assert _wait_for(lambda: _names("on_alert") == [1], limit=2.0)


def test_stop_takes_about_stop_s_in_all_with_two_hung_plugins():
    with _env() as root:
        saved = AO.STOP_S
        gate = threading.Event()
        REC.hook = lambda what: gate.wait() if what == "on_alert" else None
        AO.STOP_S = 0.5
        try:
            os.environ[AO.ENV] = f"{_plugin(root, 'hung_a')}:{_plugin(root, 'hung_b')}"
            AO.start()
            assert _wait_for(lambda: _count("create") == 2)
            AO._offer_all(_alert(1))
            assert _wait_for(lambda: _count("on_alert") == 2)
            started = time.monotonic()
            AO.stop()
            elapsed = time.monotonic() - started
            assert elapsed < 1.5 * AO.STOP_S, elapsed
        finally:
            gate.set()
            AO.STOP_S = saved


def test_each_plug_in_gets_its_own_copy_of_an_alert():
    with _env() as root:
        os.environ[AO.ENV] = f"{_plugin(root / 'm1', 'mut_a', MUTATOR)}:{_plugin(root / 'm2', 'mut_b', MUTATOR)}"
        AO.start()
        AO._offer_all(_alert(1))
        assert _wait_for(lambda: len(_names("seen")) == 2)
        assert _names("seen") == ["job_failed", "job_failed"]


def test_start_wires_the_tap_so_an_emitted_alert_reaches_on_alert_and_stop_removes_it():
    with _env() as root:
        os.environ[AO.ENV] = str(_plugin(root, "tapped"))
        AO.start()
        assert N.notifications._tap is not None
        N.notifications._emit(N.notifications._get_state("tap1"), "tap1", "job_failed", "high", {})
        assert _wait_for(lambda: _names("on_alert") == ["job_failed"])
        AO.stop()
        assert N.notifications._tap is None


def test_tap_gets_a_copy_and_a_raising_tap_is_harmless():
    nm = N.NotificationManager()
    state = nm._get_state("p1")
    got: list = []
    nm.wire_tap(got.append)
    nm._emit(state, "p1", "job_failed", "high", {"k": 1})
    assert got == [state.alerts[-1]] and got[0] is not state.alerts[-1]
    nm.wire_tap(lambda alert: 1 / 0)
    nm._emit(state, "p1", "job_failed", "high", {"k": 2})
    assert len(state.alerts) == 2
    nm.wire_tap(None)
    nm._emit(state, "p1", "job_failed", "high", {"k": 3})
    assert len(got) == 1


def test_data_folder_is_made_with_mode_0o700():
    with _env() as root:
        runner = AO.Runner(_plugin(root, "modes"), clock=FakeClock())
        runner.step(0.0)
        data = Path(os.environ["HOME"]) / ".bambu-mcp" / "plugins" / "modes"
        assert runner.loaded and data.stat().st_mode & 0o777 == 0o700


def test_plug_in_with_a_second_file_loads_and_a_failed_load_drops_both_modules():
    with _env() as root:
        folder = _plugin(root, "pkg", PLUGIN.replace('R.hit("import")', 'from . import other\nR.hit("import")', 1))
        (folder / "other.py").write_text("VALUE = 1\n")
        good = AO.Runner(folder, clock=FakeClock())
        good.step(0.0)
        assert good.loaded, good.last_error
        bad = _plugin(root, "pkg2", 'from . import other\nraise RuntimeError("no")\n')
        (bad / "other.py").write_text("VALUE = 2\n")
        failing = AO.Runner(bad, clock=FakeClock())
        failing.step(0.0)
        assert not failing.loaded
        assert not [k for k in sys.modules if k == AO._PREFIX + "pkg2" or k.startswith(AO._PREFIX + "pkg2.")]


@contextmanager
def _printer(name: str, printer):
    manager = SM.session_manager
    manager._printers[name] = printer
    manager.is_connected = lambda n: True
    try:
        yield AO.Host(name, Path("/unused"))
    finally:
        manager._printers.pop(name, None)
        del manager.is_connected


class _Printer:
    """The attributes SessionManager and the look read off a BambuPrinter."""

    def __init__(self, state: BambuState, job=None, light: str = "") -> None:
        self.printer_state = state
        self.active_job_info = job
        self._light_state = light

    @property
    def light_state(self) -> bool:
        return self._light_state == "on"


def _state(**kw) -> BambuState:
    return BambuState(wifi_signal_strength="-43dBm", **kw)


@contextmanager
def _camera(monitors: dict, capture):
    """Stand in for camera.job_monitor, which needs av and numpy."""
    names = ("camera", "camera.job_monitor")
    saved = {k: sys.modules.get(k) for k in names}
    job_monitor = types.SimpleNamespace(_monitors=monitors, _capture_one_frame=capture)
    sys.modules["camera"] = types.SimpleNamespace(job_monitor=job_monitor)
    sys.modules["camera.job_monitor"] = job_monitor
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_look_is_none_without_state_or_telemetry():
    with _printer("lk1", _Printer(BambuState())) as host:
        assert host.look("lk1") is None
    with _printer("lk1b", _Printer(_state())) as host:
        assert host.look("nobody") is None


def test_look_has_no_job_fields_when_there_is_no_job():
    with _printer("lk2", _Printer(_state(gcode_state="pause"))) as host:
        look = host.look("lk2")
    assert look.gcode_state == "PAUSE" and look.stage_id is None and look.stage_name == ""
    assert (look.layer, look.total_layers, look.percent, look.remaining_min, look.plate_num) == (None,) * 5
    assert look.subtask_name == "" and look.gcode_file == "" and look.connected is True


def test_look_reads_the_job_and_telemetry_age_is_none_without_a_monitor():
    job = ActiveJobInfo(stage_id=1, current_layer=3, total_layers=10, print_percentage=30,
                        remaining_minutes=12, subtask_name="sub", gcode_file="f.gcode", plate_num=2)
    with _camera({}, None), _printer("lk3", _Printer(_state(), job=job)) as host:
        look = host.look("lk3")
    assert (look.layer, look.total_layers, look.percent, look.remaining_min) == (3, 10, 30, 12)
    assert (look.subtask_name, look.gcode_file, look.plate_num) == ("sub", "f.gcode", 2)
    assert look.telemetry_age_s is None and look.read_at.endswith("+00:00")


def test_look_and_frame_answer_none_when_the_source_raises_and_age_comes_from_the_monitor():
    class Monitor:
        def telemetry_age_s(self) -> float:
            return 4.5

    def boom(*_args):
        raise RuntimeError("source down")

    with _camera({"ag1": Monitor()}, boom), _printer("ag1", _Printer(_state())) as host:
        assert host.look("ag1").telemetry_age_s == 4.5
        assert host.frame("ag1") is None
        SM.session_manager.get_state = boom
        try:
            assert host.look("ag1") is None
        finally:
            del SM.session_manager.get_state


def test_host_passes_the_frame_and_the_printer_names_through_and_logs_a_failed_read():
    import auth

    lines = _Grab()
    host = AO.Host("pass", Path("/nowhere"))
    host.log.addHandler(lines)
    real = auth.get_configured_printer_names
    auth.get_configured_printer_names = lambda: ["one", "two"]

    def boom(*_args):
        raise RuntimeError("source down")

    try:
        assert host.printers() == ["one", "two"]
        with _camera({}, lambda printer: b"jpg " + printer.encode()):
            assert host.frame("one") == b"jpg one"
        with _camera({}, boom):
            assert host.frame("one") is None
        SM.session_manager.get_state = boom
        try:
            assert host.look("one") is None
        finally:
            del SM.session_manager.get_state
    finally:
        auth.get_configured_printer_names = real
        host.log.removeHandler(lines)
    assert lines.lines == ["frame failed for one: RuntimeError", "look failed for one: RuntimeError"]


def test_look_leaves_out_a_historical_fault_and_keeps_the_active_one():
    hms = [
        {"type": "device_error", "code": "E1", "msg": "err", "severity": "Fatal"},
        {"type": "device_hms", "code": "H1", "msg": "active", "severity": "Fatal"},
        {"type": "device_hms", "code": "H2", "msg": "old", "severity": "Fatal"},
    ]
    with _printer("lk4", _Printer(_state(hms_errors=hms))) as host:
        assert host.look("lk4").faults == (("E1", "err"), ("H1", "active"))


def test_look_light_is_unknown_until_it_is_set():
    with _printer("lk5", _Printer(_state(), light="")) as host:
        assert host.look("lk5").light_on is None
    with _printer("lk5", _Printer(_state(), light="on")) as host:
        assert host.look("lk5").light_on is True


def test_look_is_frozen_and_host_offers_no_write():
    with _printer("lk6", _Printer(_state())) as host:
        look = host.look("lk6")
    try:
        look.printer = "x"
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("PrinterLook is not frozen")
    names = sorted(n for n in dir(AO.Host("lk6", Path("/unused"))) if not n.startswith("_"))
    assert names == ["data_dir", "frame", "log", "look", "printers"]


def test_server_info_has_the_field():
    import tools.system as system
    with _env():
        info = system.get_server_info()
    assert info.get("alert_plugins") == [], info


@contextmanager
def _stubbed(**mods):
    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_server_startup_and_shutdown_call_alert_outlet_and_a_raising_one_breaks_nothing():
    import server
    calls: list[str] = []

    def rec(name, fail=False):
        def call(*_args, **_kw):
            calls.append(name)
            if fail:
                raise RuntimeError("down")
        return call

    session = types.SimpleNamespace(register_update_callback=rec("register"), start_all=rec("start_all"),
                                    stop_all=rec("session_stop"))
    collector = types.SimpleNamespace(register_printer=rec("collector"))
    mods = dict(
        session_manager=types.SimpleNamespace(session_manager=session),
        data_collector=types.SimpleNamespace(data_collector=collector),
        auth=types.SimpleNamespace(get_configured_printer_names=lambda: []),
        api_server=types.SimpleNamespace(start=rec("api"), SERVER_VERSION=None),
        camera=types.SimpleNamespace(job_monitor=types.SimpleNamespace(stop_all=rec("job_stop"))),
        **{"camera.mjpeg_server": types.SimpleNamespace(
            mjpeg_server=types.SimpleNamespace(stop_all=rec("mjpeg_stop")))},
    )
    with _stubbed(**mods, alert_outlet=types.SimpleNamespace(start=rec("alert_start", True),
                                                             stop=rec("alert_stop", True))):
        server._startup()
        assert "alert_start" in calls and "api" in calls
        calls.clear()
        server._shutdown()
        assert "alert_stop" in calls and {"job_stop", "mjpeg_stop", "session_stop"} <= set(calls)


def _fuzz_step(runner: AO.Runner, now: float) -> None:
    due = runner.next_tick if runner.loaded else None
    ticks = _count("tick")
    runner.step(now)
    if due is not None and due <= now:
        assert _count("tick") > ticks, "a due tick was put off"
        assert now - due <= AO.TICK_S, "a tick started more than TICK_S after it was due"


def _fuzz_check(runner: AO.Runner, offered: int) -> None:
    given = _names("on_alert")
    assert given == sorted(set(given)), "an alert was given twice or out of order"
    row = runner.row()
    assert len(given) + row["queued"] + row["dropped"] == offered
    outcomes = [raised for what, raised in REC.outcomes if what in ("on_alert", "tick")]
    last = outcomes[-AO.FAIL_LIMIT:]
    assert (row["state"] == "failing") == (len(last) == AO.FAIL_LIMIT and all(last))


def test_fuzz():
    with _env() as root:
        for seed in range(300):
            _reset()
            rng = random.Random(seed)
            clock = FakeClock()
            runner = AO.Runner(_plugin(root, f"fz{seed}"), clock=clock)

            def slow(what: str) -> None:
                if what in ("on_alert", "tick"):
                    clock.t += 3.0

            offered = 0
            for _ in range(200):
                op = rng.random()
                if op < 0.30:
                    runner.offer(_alert(offered))
                    offered += 1
                elif op < 0.55:
                    _fuzz_step(runner, clock.t)
                elif op < 0.75:
                    clock.t += rng.uniform(0.0, 7.0)
                    _fuzz_step(runner, clock.t)
                elif op < 0.85:
                    REC.raises = {w: (ValueError("x") if rng.random() < 0.5 else SystemExit(2))
                                  for w in ("on_alert", "tick", "health") if rng.random() < 0.4}
                elif op < 0.92:
                    REC.broken = rng.random() < 0.3
                else:
                    REC.hook = slow if rng.random() < 0.5 else None
                _fuzz_check(runner, offered)


if __name__ == "__main__":
    for _name, _fn in list(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            print("ok", _name)
