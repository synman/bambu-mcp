"""Alert plug-ins: trusted folders that get printer alerts and a read-only look at the printers.

Setting ``BAMBU_MCP_ALERT_PLUGINS`` holds absolute folder paths split by ``:``. A folder's name is its plug-in's
name. Every call into plug-in code runs on that plug-in's own thread, so a slow plug-in never blocks the server.
The plug-in runs code the operator chose: only a trusted folder belongs in the setting. Nothing here writes to a
printer.
"""

from __future__ import annotations

import collections
import copy
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("bambu_mcp." + __name__)

ENV = "BAMBU_MCP_ALERT_PLUGINS"
API = 1
TICK_S = 15.0
RETRY_S = 60.0
STUCK_S = 120.0
STOP_S = 5.0
QUEUE_MAX = 200
FAIL_LIMIT = 5
HEALTH_MAX = 4096
_NAME = re.compile(r"[a-z0-9_]+")
_PREFIX = "bambu_alert_plugin_"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _error(what: str, exc: BaseException) -> dict:
    try:
        text = str(exc)[:200]  # plug-in code: its __str__ may exit any way, so every exit is caught
    except BaseException as why:
        log.warning("alert plug-in error text unavailable: %s", type(why).__name__)
        text = "<unprintable>"
    return {"at": _utc_now(), "what": what, "error": f"{type(exc).__name__}: {text}"}


@dataclass(frozen=True)
class PrinterLook:
    """A read-only snapshot of one printer, as a plug-in may see it."""

    printer: str
    connected: bool
    telemetry_age_s: float | None
    gcode_state: str
    stage_id: int | None
    stage_name: str
    print_error: int
    faults: tuple[tuple[str, str], ...]
    subtask_name: str
    gcode_file: str
    plate_num: int | None
    layer: int | None
    total_layers: int | None
    percent: int | None
    remaining_min: int | None
    light_on: bool | None
    read_at: str


def _look(printer: str) -> PrinterLook | None:
    from camera import job_monitor
    from notifications import _from_telemetry, _job_stage_id, _stage_name
    from session_manager import session_manager
    from tools.state import _apply_hms_historical

    state = session_manager.get_state(printer)
    if state is None or not _from_telemetry(state):
        return None
    job = session_manager.get_job(printer)
    sid = _job_stage_id(job)

    def field(attr: str) -> Any:
        return getattr(job, attr, None) if job is not None else None

    faults = tuple((str(e.get("code", "")), str(e.get("msg", "")))
                   for e in _apply_hms_historical(state.hms_errors or []) if e.get("severity") != "Historical")
    device = session_manager.get_printer(printer)
    light = None if device is None or getattr(device, "_light_state", "") == "" else bool(device.light_state)
    monitor = job_monitor._monitors.get(printer)
    return PrinterLook(
        printer=printer,
        connected=session_manager.is_connected(printer),
        telemetry_age_s=monitor.telemetry_age_s() if monitor is not None else None,
        gcode_state=str(state.gcode_state).upper(),
        stage_id=sid,
        stage_name=_stage_name(sid) if sid is not None else "",
        print_error=int(state.print_error),
        faults=faults,
        subtask_name=field("subtask_name") or "",
        gcode_file=field("gcode_file") or "",
        plate_num=field("plate_num"),
        layer=field("current_layer"),
        total_layers=field("total_layers"),
        percent=field("print_percentage"),
        remaining_min=field("remaining_minutes"),
        light_on=light,
        read_at=_utc_now(),
    )


class Host:
    """What a plug-in is given: its log, its data folder and a read-only look at the printers."""

    def __init__(self, name: str, data_dir: Path) -> None:
        self.log = logging.getLogger("bambu_mcp.alert_plugin." + name)
        self.data_dir = data_dir

    def printers(self) -> list[str]:
        from auth import get_configured_printer_names
        return get_configured_printer_names()

    def look(self, printer: str) -> PrinterLook | None:
        try:
            return _look(printer)
        except Exception as exc:
            self.log.warning("look failed for %s: %s", printer, type(exc).__name__)
            return None

    def frame(self, printer: str) -> bytes | None:
        try:
            from camera.job_monitor import _capture_one_frame
            return _capture_one_frame(printer)
        except Exception as exc:
            self.log.warning("frame failed for %s: %s", printer, type(exc).__name__)
            return None


class Runner:
    """One plug-in: its folder, its state and queue, and the thread that drives it.

    ``step(now)`` does one turn on the caller's thread; the thread only steps and waits.
    """

    def __init__(self, folder: Path, clock: Callable[[], float] = time.monotonic) -> None:
        self.name = folder.name
        self.folder = folder
        self.clock = clock
        self.cond = threading.Condition()
        self.thread: threading.Thread | None = None
        self.queue: collections.deque[dict] = collections.deque()
        self.dropped = 0
        self.state = "not_loaded"
        self.loaded = False
        self.stopping = False
        self.stop_done = False
        self.plugin: Any = None
        self.failures = 0
        self.last_ok: str | None = None
        self.last_error: dict | None = None
        self.health_value: dict = {}
        self.next_load = 0.0
        self.next_tick = 0.0
        self.call_started: float | None = None
        self.stuck_logged = False

    def reject(self, error: str) -> None:
        """Never load: used for a second folder that takes a name already in use."""
        with self.cond:
            self.next_load = float("inf")
            self.last_error = _error("start", ValueError(error))
        log.error("alert plugin %s: not loaded: %s", self.name, error)

    def offer(self, alert: dict) -> None:
        with self.cond:
            if self.stopping:
                return
            if len(self.queue) >= QUEUE_MAX:
                self.queue.popleft()
                self.dropped += 1
            self.queue.append(alert)
            self._shown()
            self.cond.notify_all()

    def halt(self) -> None:
        with self.cond:
            self.stopping = True
            self.cond.notify_all()

    def run(self) -> None:
        while True:
            try:
                wait = self.step(self.clock())
            except BaseException as exc:  # a step never ends the thread: the failure is logged and the loop goes on
                log.error("alert plugin %s: runner step failed: %s", self.name, type(exc).__name__)
                wait = RETRY_S
            with self.cond:
                if self.stop_done:
                    return
                self.cond.wait_for(lambda: self.stopping or (self.loaded and bool(self.queue)), timeout=wait)

    def step(self, now: float) -> float:
        """One turn. Plug-in code runs only here. Returns how many seconds the thread may wait."""
        if self._is_stopping():
            self._finish()
            return 0.0
        if not self.loaded:
            if now >= self.next_load:
                self._load(now)
            return self._wait(now)
        with self.cond:
            alert = self.queue.popleft() if self.queue else None
        if alert is not None:
            self._call_and_count("on_alert", lambda: self.plugin.on_alert(alert))
        with self.cond:
            empty = not self.queue
        if (now >= self.next_tick or (alert is not None and empty)) and not self._is_stopping():
            self._tick()
        with self.cond:
            pending = bool(self.queue)
        return 0.0 if pending else self._wait(now)

    def row(self) -> dict:
        with self.cond:
            return {"name": self.name, "state": self._shown(), "last_ok": self.last_ok,
                    "last_error": self.last_error, "queued": len(self.queue), "dropped": self.dropped,
                    "health": self.health_value}

    def _is_stopping(self) -> bool:
        with self.cond:
            return self.stopping

    def _shown(self) -> str:
        """The state a reader sees. Call with the condition held."""
        if self.call_started is not None and self.clock() - self.call_started > STUCK_S:
            if not self.stuck_logged:
                self.stuck_logged = True
                log.warning("alert plugin %s: a call has run past %s s", self.name, STUCK_S)
            return "stuck"
        return self.state

    def _wait(self, now: float) -> float:
        due = self.next_tick if self.loaded else self.next_load
        return min(RETRY_S, max(0.0, due - now))

    def _call(self, what: str, fn: Callable[[], Any]) -> bool:
        """Run one plug-in call without the condition held. Returns False when it raised."""
        with self.cond:
            self.call_started = self.clock()
            self.stuck_logged = False
        try:
            fn()
        except BaseException as exc:  # any exit from plug-in code, cancellation included, is one failed call
            level = logging.ERROR if what == "load" else logging.WARNING
            log.log(level, "alert plugin %s: %s raised %s", self.name, what, type(exc).__name__)
            err = _error(what, exc)  # runs without the condition held: str(exc) is plug-in code
            with self.cond:
                self.call_started = None
                self.last_error = err
            return False
        with self.cond:
            self.call_started = None
        return True

    def _call_and_count(self, what: str, fn: Callable[[], Any]) -> None:
        ok = self._call(what, fn)
        with self.cond:
            if ok:
                self.failures = 0
                self.state = "running"
                self.last_ok = _utc_now()
            else:
                self.failures += 1
                self.state = "failing" if self.failures >= FAIL_LIMIT else "running"

    def _tick(self) -> None:
        self._call_and_count("tick", lambda: self.plugin.tick())
        self._snapshot_health()
        self.next_tick = self.clock() + TICK_S

    def _snapshot_health(self) -> None:
        """Keep a copy of the plug-in's health. A bad value leaves the last good one and sets last_error."""
        box: list[dict] = []
        # The whole copy runs inside the guarded call. json.loads gives a fresh dict, never the plug-in's own.
        if not self._call("health", lambda: box.append(json.loads(self._health_text()))):
            return
        with self.cond:
            self.health_value = box[0]

    def _health_text(self) -> str:
        value = self.plugin.health()
        if not isinstance(value, dict):
            raise ValueError("health() must return a dict")
        text = json.dumps(value)
        if len(text) > HEALTH_MAX:
            raise ValueError(f"health() is over {HEALTH_MAX} JSON characters")
        return text

    def _load(self, now: float) -> None:
        if self._call("load", self._load_plugin):
            with self.cond:
                self.loaded = True
                self.state = "running"
                self.failures = 0
            self.next_tick = now
        else:
            self._drop_modules()
            self.next_load = now + RETRY_S

    def _load_plugin(self) -> None:
        if not self.folder.is_absolute():
            raise ValueError("path is not absolute")
        if not _NAME.fullmatch(self.name):
            raise ValueError("folder name must match ^[a-z0-9_]+$")
        mod = _PREFIX + self.name
        init = self.folder / "__init__.py"
        spec = importlib.util.spec_from_file_location(mod, init)  # an __init__.py file is a package: `from . import x` works
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod] = module
        spec.loader.exec_module(module)
        if type(getattr(module, "API_VERSION", None)) is not int or module.API_VERSION != API:
            raise ValueError(f"API_VERSION must be exactly {API}")
        data = Path.home() / ".bambu-mcp" / "plugins" / self.name
        data.mkdir(parents=True, mode=0o700, exist_ok=True)
        plugin = module.create(Host(self.name, data))
        plugin.start()
        self.plugin = plugin

    def _drop_modules(self) -> None:
        mod = _PREFIX + self.name
        # list() is one snapshot, so another thread's import cannot change the dict under this walk.
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)

    def _finish(self) -> None:
        if self.loaded:
            self._call("stop", lambda: self.plugin.stop())
        with self.cond:
            self.stop_done = True


_lock = threading.Lock()
_runners: list[Runner] = []
_watch_end = threading.Event()


def _watch(runners: list[Runner], end: threading.Event) -> None:
    """Read each state once per tick, so a stuck call is logged even when no alert comes and nobody asks."""
    while not end.wait(TICK_S):
        for runner in runners:
            runner.row()


def _offer_all(alert: dict) -> None:
    with _lock:
        runners = list(_runners)
    for runner in runners:
        runner.offer(copy.deepcopy(alert))


def start() -> None:
    """Load the plug-ins named in the setting. Read once; a second call does nothing."""
    global _watch_end
    with _lock:
        if _runners:
            return
        parts = [p for p in os.environ.get(ENV, "").split(":") if p]
        if not parts:
            return
        names: set[str] = set()
        for part in parts:
            runner = Runner(Path(part))
            if runner.name in names:
                runner.reject("name is taken by an earlier folder")
            names.add(runner.name)
            _runners.append(runner)
        for runner in _runners:
            runner.thread = threading.Thread(target=runner.run, name="alert-plugin-" + runner.name, daemon=True)
            runner.thread.start()
        _watch_end = threading.Event()
        threading.Thread(target=_watch, args=(list(_runners), _watch_end), name="alert-plugin-watch", daemon=True).start()
    from notifications import notifications
    notifications.wire_tap(_offer_all)


def stop() -> None:
    """Tell every plug-in to stop, then wait for their threads, STOP_S in all."""
    with _lock:
        runners = list(_runners)
        _runners.clear()
        _watch_end.set()
    if runners:
        from notifications import notifications
        notifications.wire_tap(None)
    for runner in runners:
        runner.halt()
    deadline = time.monotonic() + STOP_S
    for runner in runners:
        if runner.thread is not None:
            runner.thread.join(max(0.0, deadline - time.monotonic()))


def health() -> list[dict]:
    with _lock:
        runners = list(_runners)
    return [runner.row() for runner in runners]
