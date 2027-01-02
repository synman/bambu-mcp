"""
Telemetry dashboard chart tool.

Renders a responsive multi-panel HTML dashboard using matplotlib SVGs
and opens it in the default browser.
"""
from __future__ import annotations

import errno
import hashlib
import io
import json
import logging
import math
import os
import re
import textwrap
import threading
import time
import webbrowser
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Optional

import matplotlib
matplotlib.use("Agg")  # must be set before any other matplotlib imports
import matplotlib.colors as mcolors
import matplotlib.dates as mdates
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.figure import Figure
from matplotlib.lines import Line2D

import public_url
from camera import bed_area, failure_watch, plate_view
from tools.url_factory import _q

log = logging.getLogger("bambu_mcp." + __name__)

# ── Dark colour palette ───────────────────────────────────────────────────────
_BG      = "#0d1117"
_PANEL   = "#161b22"
_BORDER  = "#30363d"
_TEXT    = "#c9d1d9"
_MUTED   = "#8b949e"
_BLUE    = "#58a6ff"
_GREEN   = "#3fb950"
_AMBER   = "#f5a623"
_RED     = "#ff7b72"
_PURPLE  = "#d2a8ff"
_ORANGE  = "#ffa657"

_TEMP_COLORS = {
    "tool":    _RED,
    "tool_1":  _ORANGE,
    "bed":     _GREEN,
    "chamber": _BLUE,
}
_FAN_COLORS = [_BLUE, "#79c0ff", _GREEN, _PURPLE]   # part, aux, exhaust, heatbreak
_STATE_COLORS = {
    "RUNNING": _GREEN,
    "PAUSE":   _AMBER,
    "FAILED":  _RED,
    "FINISH":  _BLUE,
    "IDLE":    _MUTED,
    "PREPARE": _PURPLE,
}

# pyplot keeps one figure list for the whole process, so only one dashboard is drawn at a time.
_DRAW = threading.Lock()

# ── Helpers ───────────────────────────────────────────────────────────────────

# Directory open_charts writes the static dashboard into: /tmp/bambu-charts-<name>.html.
_CHARTS_DIR = Path("/tmp")

# Longest file name, in UTF-8 bytes, open_charts will ask the filesystem for (the usual limit is 255).
_MAX_LEAF_BYTES = 200

# Characters that cannot sit inside ONE file name: the path separators, control characters, lone surrogates,
# and "%" itself (encoded so two distinct printer names give two distinct file NAMES; the filesystem may
# still fold two such names onto one file, e.g. APFS ignores case and Unicode normalisation).
_UNSAFE_FILENAME_CHARS = re.compile(r"[/\\%\x00-\x1f\x7f\ud800-\udfff]")


def _leaf_name(prefix: str, name: str, suffix: str) -> str:
    """The file name for a printer name: ``prefix``, the name, ``suffix``.

    Only the characters in _UNSAFE_FILENAME_CHARS are percent-encoded; spaces, non-ASCII and everything else are
    kept. A name that would make the file name longer than _MAX_LEAF_BYTES UTF-8 bytes is cut to fit and given
    "-<first 12 hex of the SHA-256 of the exact name>" before the suffix, so two long names sharing a head still
    get different file names.
    """
    stem = prefix + _UNSAFE_FILENAME_CHARS.sub(lambda m: f"%{ord(m.group()):02X}", name)
    if len((stem + suffix).encode()) > _MAX_LEAF_BYTES:
        digest = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        room = _MAX_LEAF_BYTES - len(f"-{digest}{suffix}")
        stem = stem.encode()[:room].decode(errors="ignore") + "-" + digest
    return stem + suffix


def _dir_child(leaf: str) -> Path | None:
    """The path of a file name directly inside _CHARTS_DIR, or None when it would not stay there.

    The path is resolved and must be a direct child of the resolved directory: a symlink planted at the target
    resolves elsewhere and is refused instead of followed.
    """
    out = _CHARTS_DIR / leaf
    try:
        return out if out.resolve().parent == _CHARTS_DIR.resolve() else None
    except (OSError, RuntimeError) as exc:  # unresolvable target (e.g. a symlink loop)
        log.warning("chart file path could not be resolved: %s", type(exc).__name__)
        return None


def _chart_file_path(name: str) -> Path | None:
    """The static dashboard file for a printer name, or None when it would not stay inside _CHARTS_DIR."""
    return _dir_child(_leaf_name("bambu-charts-", name, ".html"))


def _write_private(out: Path, data: bytes, what: str) -> dict | None:
    """Write data to out, created readable by its owner only, never through a symbolic link.

    None when written. Otherwise the error dict: ``unsafe_output_path`` when out is a symbolic link (logged at
    warning), else ``write_failed`` (logged at warning). ``what`` names the file in the messages.
    """
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except OSError as e:
        if e.errno == errno.ELOOP or out.is_symlink():   # O_NOFOLLOW refused a symlink planted after the check
            log.warning("%s is a symbolic link; nothing written", what)
            return {"error": "unsafe_output_path", "detail": f"{what} is a symbolic link; nothing was written"}
        log.warning("%s cannot be written: %s", what, type(e).__name__)
        return {"error": "write_failed", "detail": str(e)}
    return None


def _style(ax, title: str = "") -> None:
    """Apply dark theme to an axes object."""
    ax.set_facecolor(_PANEL)
    if title:
        ax.set_title(title, color=_TEXT, fontsize=8, pad=5)
    ax.tick_params(colors=_MUTED, labelsize=7)
    for spine in ax.spines.values():
        spine.set_edgecolor(_BORDER)
    ax.yaxis.label.set_color(_MUTED)
    ax.xaxis.label.set_color(_MUTED)


def _no_data(ax, msg: str = "No data available") -> None:
    ax.text(0.5, 0.5, msg, transform=ax.transAxes,
            ha="center", va="center", color=_MUTED, fontsize=9)
    ax.set_xticks([])
    ax.set_yticks([])


def _svg(fig) -> str:
    """Render a matplotlib figure to an inline SVG string and close the figure."""
    buf = io.BytesIO()
    fig.savefig(buf, format="svg", bbox_inches="tight", facecolor=_BG)
    plt.close(fig)
    raw = buf.getvalue().decode("utf-8")
    # Strip XML declaration and DTD — keep only the <svg> element for inline embedding.
    lines = raw.splitlines()
    start = next((i for i, ln in enumerate(lines) if "<svg" in ln), 0)
    return "\n".join(lines[start:])


def _legend(ax, handles, **kw) -> None:
    ax.legend(handles=handles, fontsize=6, facecolor=_PANEL, labelcolor=_TEXT,
              edgecolor=_BORDER, **kw)


def _to_dt(ts_list: list) -> list:
    """Convert a list of epoch-float timestamps to datetime objects for matplotlib."""
    return [datetime.fromtimestamp(t) for t in ts_list]


def _apply_time_axis(ax) -> None:
    """Show a formatted HH:MM time axis on *ax*."""
    ax.xaxis.set_visible(True)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
    plt.setp(ax.get_xticklabels(), fontsize=6, color=_MUTED, rotation=0, ha="center")


def _draw_events(ax, events: list, dt_range=None) -> None:
    """Draw vertical event markers on *ax* with a small rotated label."""
    if not events:
        return
    for ev in events:
        try:
            dt = datetime.fromtimestamp(ev["t"])
            if dt_range and not (dt_range[0] <= dt <= dt_range[1]):
                continue
            ax.axvline(dt, color=_MUTED, linestyle=":", linewidth=0.5, alpha=0.6)
            ax.text(dt, 1.01, ev["label"], transform=ax.get_xaxis_transform(),
                    fontsize=4.5, color=_MUTED, rotation=45, va="bottom",
                    ha="left", clip_on=True)
        except Exception as exc:
            log.debug("chart event marker not drawn: %s", type(exc).__name__)


# ── Panel renderers ───────────────────────────────────────────────────────────

def _row_temps(data: dict, is_h2d: bool, events: list | None = None) -> str:
    evs = events or []
    fig, (ax_nozzle, ax_bed) = plt.subplots(1, 2, figsize=(16, 3.2), facecolor=_BG)
    fig.subplots_adjust(wspace=0.12)

    # Nozzle(s)
    nozzle_title = "Left Nozzle & Right Nozzle" if is_h2d else "Nozzle Temperature"
    _style(ax_nozzle, nozzle_title)
    handles = []
    t0 = data.get("tool", {}).get("data", [])
    if t0:
        ts, vs = _to_dt([p["t"] for p in t0]), [p["v"] for p in t0]
        label = "Right Nozzle" if is_h2d else "Nozzle"
        ax_nozzle.plot(ts, vs, color=_TEMP_COLORS["tool"], linewidth=1)
        handles.append(mpatches.Patch(color=_TEMP_COLORS["tool"], label=label))
        # Target line
        t0_tgt = data.get("tool_target", {}).get("data", [])
        if t0_tgt:
            tgt_ts = _to_dt([p["t"] for p in t0_tgt])
            tgt_vs = [p["v"] for p in t0_tgt]
            ax_nozzle.plot(tgt_ts, tgt_vs, color=_TEMP_COLORS["tool"],
                           linewidth=0.7, linestyle="--", alpha=0.55)
    if is_h2d:
        t1 = data.get("tool_1", {}).get("data", [])
        if t1:
            ts1, vs1 = _to_dt([p["t"] for p in t1]), [p["v"] for p in t1]
            ax_nozzle.plot(ts1, vs1, color=_TEMP_COLORS["tool_1"], linewidth=1)
            handles.append(mpatches.Patch(color=_TEMP_COLORS["tool_1"], label="Left Nozzle"))
            t1_tgt = data.get("tool_1_target", {}).get("data", [])
            if t1_tgt:
                tgt_ts1 = _to_dt([p["t"] for p in t1_tgt])
                tgt_vs1 = [p["v"] for p in t1_tgt]
                ax_nozzle.plot(tgt_ts1, tgt_vs1, color=_TEMP_COLORS["tool_1"],
                               linewidth=0.7, linestyle="--", alpha=0.55)
    if handles:
        _legend(ax_nozzle, handles)
        _apply_time_axis(ax_nozzle)
        _draw_events(ax_nozzle, evs)
    else:
        _no_data(ax_nozzle)
    ax_nozzle.set_ylabel("°C", fontsize=7)

    # Bed + Chamber
    _style(ax_bed, "Bed & Chamber Temperature")
    handles_bc = []
    for key, label in [("bed", "Bed"), ("chamber", "Chamber")]:
        s = data.get(key, {}).get("data", [])
        if s:
            ax_bed.plot(_to_dt([p["t"] for p in s]), [p["v"] for p in s],
                        color=_TEMP_COLORS[key], linewidth=1)
            handles_bc.append(mpatches.Patch(color=_TEMP_COLORS[key], label=label))
            # Target dashed line
            s_tgt = data.get(f"{key}_target", {}).get("data", [])
            if s_tgt:
                ax_bed.plot(_to_dt([p["t"] for p in s_tgt]), [p["v"] for p in s_tgt],
                            color=_TEMP_COLORS[key], linewidth=0.7,
                            linestyle="--", alpha=0.55)
    if handles_bc:
        _legend(ax_bed, handles_bc)
        _apply_time_axis(ax_bed)
        _draw_events(ax_bed, evs)
    else:
        _no_data(ax_bed)
    ax_bed.set_ylabel("°C", fontsize=7)

    return _svg(fig)


def _row_fans(data: dict, events: list | None = None) -> str:
    evs = events or []
    fig, ax = plt.subplots(1, 1, figsize=(16, 2.4), facecolor=_BG)
    _style(ax, "Fan Speeds")
    fan_defs = [
        ("part_fan",     "Part Cooling"),
        ("aux_fan",      "Aux"),
        ("exhaust_fan",  "Exhaust"),
        ("heatbreak_fan","Heatbreak"),
    ]
    handles = []
    for (key, label), color in zip(fan_defs, _FAN_COLORS):
        s = data.get(key, {}).get("data", [])
        if s:
            ax.step(_to_dt([p["t"] for p in s]), [p["v"] for p in s],
                    color=color, linewidth=0.9, where="post")
            handles.append(mpatches.Patch(color=color, label=label))
    if handles:
        _legend(ax, handles, ncol=4)
        _apply_time_axis(ax)
        _draw_events(ax, evs)
    else:
        _no_data(ax)
    ax.set_ylabel("%", fontsize=7)
    ax.set_ylim(-5, 105)
    return _svg(fig)


_ARMS = ("SCORE", "LIFT", "RISE", "SUREST BOX", "LASTING")
_ARM_TEXT = {
    "SCORE": "How much tangle the last picture shows",
    "LIFT": "How far the last few pictures are above this camera's normal",
    "RISE": "How fast it got worse within this print",
    "SUREST BOX": "How sure the detector is of its best find",
    "LASTING": "How long it has gone on",
}
_DRIVER_CAPTION = "What pushes the reading toward failing. The detector knows a tangle, not its cause."


def _driver_arms(watch: dict | None, history: list) -> dict | None:
    """The five failure drivers of the watch's last judged picture, each from 0 to 1 and cut off at 1.

    None for no shape.

    The limits are the watch's own (failure_watch.LOW, HIGH and RATIO, and START_FRAMES for the streak). None when
    there is no watch or no last picture, when the last picture's state is not clear, suspect or failing, when the
    printer is RUNNING or PAUSE while the watch is not_watching or starting, or when the history holds no judged row
    of the last picture's run. Rows that judged nothing are passed over; rows of another run are ignored.
    """
    last = (watch or {}).get("last")
    if not watch or not last:
        return None
    if last.get("state") not in ("clear", "suspect", "failing"):
        return None
    if watch.get("gcode_state") in ("RUNNING", "PAUSE") and watch.get("state") in ("not_watching", "starting"):
        return None
    run = last.get("run_id")
    own = [r for r in history if r.get("run_id") == run]
    if not any(r.get("frame_score") is not None for r in own):
        return None
    lift = last.get("lift") or 0.0
    print_lift = last.get("print_lift") or 0.0
    if lift < failure_watch.LOW:
        rise = 0.0
    elif print_lift <= 0:
        rise = 1.0
    else:
        rise = lift / (failure_watch.RATIO * print_lift)
    surest = max((b["confidence"] for b in last["boxes"] if b["on_bed"]), default=0.0)
    streak = 0
    for row in reversed(own):
        if row.get("frame_score") is None:
            continue
        if row.get("lift") is None or row["lift"] < failure_watch.LOW:
            break
        streak += 1
    return {
        "SCORE": min(1.0, (last.get("frame_score") or 0.0) / failure_watch.HIGH),
        "LIFT": min(1.0, max(0.0, lift) / failure_watch.HIGH),
        "RISE": min(1.0, rise),
        "SUREST BOX": min(1.0, surest),
        "LASTING": min(1.0, streak / failure_watch.START_FRAMES),
    }


def _num(value) -> float:
    """A stored number, or NaN where the tick judged nothing, so a line breaks there instead of dropping to zero."""
    return np.nan if value is None else float(value)


def _local_time(iso: str | None) -> str:
    """An ISO 8601 time in the server's local time, with its zone label."""
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%m/%d/%Y %I:%M %p %Z")
    except (TypeError, ValueError) as exc:
        log.warning("failure drivers: judged time is not a time: %s", type(exc).__name__)
        return "time unknown"


def _ended(watch: dict | None) -> bool:
    """True when the watch's last judged picture is from a job that has ended."""
    return bool(((watch or {}).get("last") or {}).get("past"))


def _job_name(watch: dict | None) -> str:
    """The last judged picture's job name for a title, cut to 60 characters; "unknown job" when there is none."""
    return (((watch or {}).get("last") or {}).get("job_name") or "unknown job")[:60]


def _health_title(watch: dict | None, has_rows: bool) -> str:
    """The Failure Reading title: the state in words, the reason after it, and the ended job when rows are drawn."""
    if not watch:
        return "Failure Reading. Now: none"
    reason = watch.get("reason") or ""
    past = f"Past job: {_job_name(watch)}. " if has_rows and _ended(watch) else ""
    return f"Failure Reading. {past}Now: {watch.get('state') or 'none'}" + (f" ({reason})" if reason else "")


def _draw_health(history: list, watch: dict | None) -> Figure:
    """The Failure Reading figure: frame score and lift on the left, time left in minutes on its own right axis."""
    fig, ax = plt.subplots(figsize=(16, 3.4), facecolor=_BG)
    _style(ax, _health_title(watch, bool(history)))
    if not history:
        state = (watch or {}).get("state") or "none"
        reason = (watch or {}).get("reason") or "none"
        _no_data(ax, f"No reading yet\nState: {state}. Reason: {reason}.")
        return fig
    ts = _to_dt([r["ts"] for r in history])
    frame = [_num(r.get("frame_score")) for r in history]
    lift = [_num(r.get("lift")) for r in history]
    left = [v for v in frame + lift if not np.isnan(v)]
    ax.plot(ts, frame, color=_RED, linewidth=1.0, label="Frame score")
    ax.plot(ts, lift, color=_BLUE, linewidth=1.0, label="Lift")
    ax.set_ylim(min([0.0] + left) - 0.02, max([1.0] + [v * 1.05 for v in left]))
    ax.set_ylabel("Score and lift", fontsize=7)
    for level, word in ((failure_watch.LOW, "suspect"), (failure_watch.HIGH, "failing")):
        ax.axhline(level, color=_MUTED, linestyle="--", linewidth=0.5)
        ax.text(1.0, level, word, transform=ax.get_yaxis_transform(), ha="right", va="bottom",
                fontsize=6, color=_MUTED)
    ax_time = ax.twinx()
    ax_time.plot(ts, [_num(r.get("remaining_min")) for r in history], color=_AMBER, linewidth=0.8,
                 linestyle=":", label="Time left (min)")
    ax_time.set_ylabel("Time left (min)", color=_AMBER, fontsize=7)
    ax_time.tick_params(colors=_AMBER, labelsize=7)
    ax_time.spines["right"].set_edgecolor(_AMBER)
    handles, labels = ax.get_legend_handles_labels()
    more, more_labels = ax_time.get_legend_handles_labels()
    # One row under the time axis, clear of the clock times and of the plot.
    ax_time.legend(handles + more, labels + more_labels, fontsize=6, facecolor=_PANEL, labelcolor=_TEXT,
                   edgecolor=_BORDER, loc="upper center", bbox_to_anchor=(0.5, -0.22), ncol=3, framealpha=1.0)
    _apply_time_axis(ax)
    return fig


def _row_health(history: list, watch: dict | None = None) -> str:
    return _svg(_draw_health(history, watch))


def _draw_radar(ax, arms: dict) -> None:
    """The five failure drivers on polar axes: rings at 0.25 steps, the outer ring named limit."""
    angles = [2 * math.pi * i / len(_ARMS) for i in range(len(_ARMS))]
    values = [arms[name] for name in _ARMS]
    ax.set_theta_offset(math.pi / 2)
    ax.set_theta_direction(-1)
    ax.set_ylim(0, 1)
    ax.set_yticks([0.25, 0.5, 0.75, 1.0])
    ax.set_yticklabels(["0.25", "0.5", "0.75", "limit"], fontsize=6, color=_MUTED)
    ax.set_xticks(angles)
    ax.set_xticklabels(_ARMS, fontsize=7, color=_TEXT)
    ax.grid(color=_BORDER, linewidth=0.5)
    ax.plot(angles + angles[:1], values + values[:1], color=_BLUE, linewidth=1.2)
    ax.fill(angles + angles[:1], values + values[:1], color=_BLUE, alpha=0.25)
    ax.plot(angles, values, linestyle="none", marker="o", markersize=3, color=_BLUE)


def _row_analysis(watch: dict | None, history: list, durations: dict) -> str:
    return _svg(_draw_analysis(watch, history, durations))


def _drivers_past(watch: dict | None, drawn: bool) -> bool:
    """True when the Failure drivers panel draws a shape from an ended job."""
    return bool(drawn and _ended(watch))


def _drivers_title(watch: dict | None, drawn: bool) -> str:
    """The Failure drivers title: the ended job when a shape from it is drawn, else the watch's state in words."""
    if _drivers_past(watch, drawn):
        return "Failure drivers. Past job"
    return f"Failure drivers. Now: {(watch or {}).get('state') or 'none'}"


def _draw_analysis(watch: dict | None, history: list, durations: dict) -> Figure:
    """The Failure drivers figure: the spider chart, its legend table, and the print state pie."""
    # 3-column layout: [spider | legend table | pie]
    fig = plt.figure(figsize=(16, 4.6), facecolor=_BG)
    gs = fig.add_gridspec(1, 3, width_ratios=[2.6, 3.8, 3.6], wspace=0.18,
                          left=0.02, right=0.98, top=0.90, bottom=0.06)
    ax_radar = fig.add_subplot(gs[0], projection="polar")
    ax_legend = fig.add_subplot(gs[1])
    ax_pie = fig.add_subplot(gs[2])

    # ── Spider chart ─────────────────────────────────────────────────────────
    arms = _driver_arms(watch, history)
    _style(ax_radar, _drivers_title(watch, arms is not None))
    if arms is None:
        state = (watch or {}).get("state") or "none"
        reason = (watch or {}).get("reason") or "none"
        ax_radar.set_axis_off()
        ax_radar.text(0.5, 0.5, f"No shape to draw\nState: {state}. Reason: {reason}.", transform=ax_radar.transAxes,
                      ha="center", va="center", color=_MUTED, fontsize=8)
    else:
        _draw_radar(ax_radar, arms)
        last = watch["last"]
        lines = []
        if last.get("past"):
            lines.append(f"past: {last.get('job_name') or 'unknown job'}, {_local_time(last.get('judged_at'))}")
        lines.append(_DRIVER_CAPTION)
        ax_radar.text(0.5, -0.16, "\n".join(lines), transform=ax_radar.transAxes, ha="center", va="top",
                      color=_MUTED, fontsize=6, wrap=True)

    # ── Legend table ──────────────────────────────────────────────────────────
    _style(ax_legend, "")
    ax_legend.axis("off")
    tbl = ax_legend.table(
        cellText=[(name, textwrap.fill(_ARM_TEXT[name], 60)) for name in _ARMS],
        colLabels=["Arm", "What it shows"],
        colWidths=[0.16, 0.84],
        cellLoc="left",
        loc="center",
        bbox=[0.0, 0.0, 1.0, 1.0],
    )
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(6.5)
    for (row, col), cell in tbl.get_celld().items():
        if row == 0:
            cell.set_facecolor("#1c2128")
            cell.set_text_props(color=_BLUE, fontweight="bold")
        else:
            cell.set_facecolor(_PANEL)
            cell.set_text_props(color=_TEXT if col == 1 else _BLUE)
        cell.set_edgecolor(_BORDER)

    # ── Print state pie ───────────────────────────────────────────────────────
    # The pie counts every job since the server started, so it is never titled as the past job's.
    past = _drivers_past(watch, arms is not None)
    _style(ax_pie, "Print State Durations. This session" if past else "Print State Durations")
    if durations:
        labels = list(durations.keys())
        sizes  = list(durations.values())
        colors = [_STATE_COLORS.get(lbl, _MUTED) for lbl in labels]
        wedges, texts, auts = ax_pie.pie(
            sizes, labels=labels, colors=colors, autopct="%1.0f%%",
            pctdistance=0.75,
            textprops={"fontsize": 7, "color": _TEXT},
            wedgeprops={"linewidth": 0.5, "edgecolor": _BG},
        )
        for at in auts:
            at.set_fontsize(6)
            at.set_color(_BG)
    else:
        _no_data(ax_pie, "No state duration data yet")

    return fig


_PLATE_POINTS = 40      # points along each side of the plate outline
# the plate's corners as seen from the front door: (name, fraction of width, fraction of depth)
_PLATE_CORNERS = (("Front-left", 0.0, 0.0), ("Front-right", 1.0, 0.0),
                  ("Back-right", 1.0, 1.0), ("Back-left", 0.0, 1.0))
_FIT_LINE = "Lens fit of 2026-12-24. Median error 0.5 to 1.9 px."
_IN_VIEW = "in view"
_HIDDEN = "hidden behind a part of the printer"
_OUTSIDE = "outside the picture"


def _plate_outline(width: float, depth: float) -> list[tuple[float, float]]:
    """Points around the plate in mm, _PLATE_POINTS to a side, closed back on the first."""
    corners = [(0.0, 0.0), (width, 0.0), (width, depth), (0.0, depth)]
    pts = []
    for (ax_x, ax_y), (bx, by) in zip(corners, corners[1:] + corners[:1]):
        for t in np.linspace(0.0, 1.0, _PLATE_POINTS, endpoint=False):
            pts.append((ax_x + (bx - ax_x) * t, ax_y + (by - ax_y) * t))
    return pts + pts[:1]


def _corner_state(view: plate_view.View, x: float, y: float, u: float, v: float) -> str:
    """In view when the fit shows the corner; else hidden when its pixel is in the picture, else outside it."""
    if view.shows(x, y, view.gap0):
        return _IN_VIEW
    width, height = view.picture
    return _HIDDEN if 0 <= u <= width and 0 <= v <= height else _OUTSIDE


def _plate_line(ax, view: plate_view.View, width: float, depth: float, gap: float, color: str):
    """The plate's outline at one bed height, as a solid line."""
    pts = [view.project(x, y, 0.0, gap) for x, y in _plate_outline(width, depth)]
    return ax.plot([u for u, _ in pts], [v for _, v in pts], color=color, linewidth=0.8)[0]


def _draw_calibration(model: str | None) -> Figure:
    """The plate as this model's camera sees it: the lens fit, the plate at two bed heights, the detector's area."""
    fig, ax = plt.subplots(1, 1, figsize=(16, 3.8), facecolor=_BG)
    fig.subplots_adjust(left=0.04, right=0.6, top=0.9, bottom=0.08)
    _style(ax, "Camera view of the plate")
    outline = bed_area.area(model)
    if outline is None:
        _no_data(ax, "No camera fit for this printer")
        return fig
    view = plate_view.view(model)
    width, depth, travel = bed_area.PLATES[model]
    pic_w, pic_h = view.picture
    ax.set_xlim(0, pic_w)
    ax.set_ylim(pic_h, 0)
    ax.set_aspect("equal")
    ax.apply_aspect()   # the names are placed against the plot's final box
    edge = ax.add_patch(mpatches.Rectangle((0, 0), pic_w, pic_h, fill=False, edgecolor=_MUTED, linewidth=0.8,
                                           zorder=2.6, clip_on=False))   # above the border of the plot, under the names
    near = _plate_line(ax, view, width, depth, view.gap0, _BLUE)
    far = _plate_line(ax, view, width, depth, travel, _AMBER)
    area_pts = outline + outline[:1]
    area, = ax.plot([u for u, _ in area_pts], [v for _, v in area_pts], color=_MUTED, linewidth=0.6, linestyle="--")
    in_view = Line2D([], [], marker="o", linestyle="none", color=_GREEN, markersize=5, markerfacecolor=_GREEN)
    hidden = Line2D([], [], marker="o", linestyle="none", color=_GREEN, markersize=5, markerfacecolor="none")
    text_rows = []
    for label, fx, fy in _PLATE_CORNERS:
        x, y = fx * width, fy * depth
        u, v = view.project(x, y, 0.0, view.gap0)
        state = _corner_state(view, x, y, u, v)
        if 0 <= u <= pic_w and 0 <= v <= pic_h:
            ax.plot([u], [v], marker="o", linestyle="none", markersize=5, color=_GREEN,
                    markerfacecolor=_GREEN if state == _IN_VIEW else "none")
            # the name stands beside its dot, on the side of the plate's middle
            left = view.project(width / 2, depth / 2, 0.0, view.gap0)[0] < u
            ax.annotate(label, xy=(u, v), xytext=(-7 if left else 7, 0), textcoords="offset points",
                        ha="right" if left else "left", va="center", fontsize=6, color=_TEXT,
                        bbox=dict(facecolor=_PANEL, edgecolor="none", pad=1.5))
        text_rows.append(f"{label} ({round(u)}, {round(v)}) px, {state}")
    items = [(near, f"Plate, bed {round(view.gap0)} mm down"), (far, f"Plate, bed {round(travel)} mm down"),
             (area, "Where a detector box counts"), (edge, "Edge of the picture"),
             (in_view, "Plate corner in view"), (hidden, "Plate corner hidden")]
    _legend(ax, [h for h, _ in items], labels=[s for _, s in items], loc="upper left",
            bbox_to_anchor=(1.02, 1.0), borderaxespad=0.0)
    for i, line in enumerate(text_rows + [_FIT_LINE]):
        ax.text(1.02, 0.55 - 0.08 * i, line, transform=ax.transAxes, clip_on=False, color=_MUTED,
                fontsize=6.5, va="top")
    return fig


def _row_calibration(model: str | None) -> str:
    return _svg(_draw_calibration(model))


def _spool_rgb(color) -> tuple:
    """Bar colour for a get_spool_info ``color``: a CSS3 name or "#RRGGBBAA"; grey when unparseable."""
    try:
        return mcolors.to_rgb(color)
    except (ValueError, TypeError) as exc:
        log.debug("spool color not parsed; using grey: %s", type(exc).__name__)
        return (0.27, 0.27, 0.27)


def _row_ams(printer_name: str) -> str:
    fig, ax = plt.subplots(1, 1, figsize=(16, 2.6), facecolor=_BG)
    _style(ax, "AMS Filament Remaining")

    spools = []
    try:
        from tools.state import get_spool_info
        info = get_spool_info(printer_name)
        # An entry with an empty type is an empty slot or holder, not a spool.
        spools = [s for s in (info.get("spools") or []) if s.get("type")]
    except Exception as e:
        log.warning("open_charts: AMS spool fetch failed: %s", e, exc_info=True)

    if not spools:
        _no_data(ax, "No AMS spool data")
        ax.axis("off")
        return _svg(fig)

    labels  = [s.get("display_name") or f"Slot {i}" for i, s in enumerate(spools)]
    # remaining_percent is -1 when the tray reports no 'remain' value (always for an external holder or an AMS Lite slot).
    remains = [s.get("remaining_percent") for s in spools]
    values  = [r if isinstance(r, (int, float)) and r >= 0 else 0 for r in remains]
    colors  = [_spool_rgb(s.get("color")) for s in spools]

    ypos = list(range(len(labels)))
    bars = ax.barh(ypos, values, color=colors, edgecolor=_BORDER, linewidth=0.4, height=0.6)
    ax.set_xlim(0, 110)
    ax.set_yticks(ypos)
    ax.set_yticklabels(labels, fontsize=7)
    ax.set_xlabel("Remaining %", fontsize=7)
    for bar, remain in zip(bars, remains):
        known = isinstance(remain, (int, float)) and remain >= 0
        ax.text(bar.get_width() + 1.5, bar.get_y() + bar.get_height() / 2,
                f"{remain:.0f}%" if known else "n/a", va="center", ha="left", fontsize=6.5, color=_TEXT)

    return _svg(fig)


# ── Main tool ─────────────────────────────────────────────────────────────────

def _draw_rows(name, series_data, is_h2d, events, history, watch, durations, model: str) -> list[str]:
    """The six dashboard rows as SVG, drawn under the pyplot lock."""
    with _DRAW:
        return [
            _row_temps(series_data, is_h2d, events),
            _row_fans(series_data, events),
            _row_health(history, watch),
            _row_analysis(watch, history, durations),
            _row_calibration(model),
            _row_ams(name),
        ]


def open_charts(name: str) -> dict:
    """Generate and open a responsive telemetry dashboard for the named printer.

    WHEN to use: the human user wants to see the printer's rolling telemetry (temperatures,
    fans, the failure reading, failure drivers) as charts in a browser tab. The dashboard also
    carries the camera's view of the plate, from the lens fit for the printer's model, and an AMS
    filament panel with the loaded spools' remaining percentage (see Notes).

    Sibling disambiguation: ``render_charts_html`` returns the same dashboard HTML as a
    string and opens nothing; ``render_charts_panels`` returns only the SVG panels.
    ``open_job_state`` opens the failure watch's last judged picture, not these time-series charts. ``get_monitoring_series`` returns a URL
    to the raw JSON series for one field, which the caller then fetches, rather than a
    rendered dashboard.

    Args:
        name: Printer name as configured (case-sensitive; see ``get_configured_printers``).

    Returns:
        ``{"output_path": str, "opened": bool}`` on success. ``output_path`` is the static
        HTML file ``/tmp/bambu-charts-{name}.html``, written on every call (created readable by its owner
        only, an existing file replaced); in the file name "/", "\\", "%" and control characters of the
        printer name are percent-encoded (so the file always sits directly inside /tmp and two different
        names give two different file names) and every other character, spaces and non-ASCII included,
        is kept as is. Different file names are not a guarantee of different files: a filesystem that
        ignores case or Unicode normalisation (APFS does both) maps names that differ only in case or
        normalisation form onto one file. A name that would make the file name longer than 200 bytes
        (UTF-8) is cut to fit and gets ``-<12 hex characters of the name's SHA-256>`` before ``.html``, so
        long names that share a head still get different file names. ``opened`` is True
        when an existing browser tab was focused or the browser was launched successfully,
        False when the browser launch reported failure. Returns ``{"error": "not_connected"}``
        when no telemetry collector exists for the printer: collectors are created only for
        printers configured when the server started, so a printer added with ``add_printer``
        at runtime returns this until the server restarts. A paused or disconnected printer
        that has a collector renders its last-collected data instead of an error.
        ``{"error": "unsafe_output_path", "detail": ...}`` (nothing written, no browser opened) when
        the file path resolves outside /tmp or is a symbolic link, which happens only if something else
        planted a symlink at that path (the file is opened without following a symlink, so one planted
        between the check and the write is refused too).
        ``{"error": "write_failed", "detail": str}`` (no browser opened) when the file cannot be written
        for any other reason (a directory at that path, no permission, a full disk).

    Notes:
        Side effects: writes the HTML file above and focuses or opens a browser tab.
        The opened URL is ``http://localhost:{api_port}/api/charts?printer={name}`` (the
        page then auto-refreshes live data every 30 s) when the API server port is known,
        otherwise the static ``file://`` URL of the written file (no live refresh). The name
        is percent-encoded in either URL, so a printer name containing a space, "&", "#" or
        "+" reaches the server intact; names made only of letters, digits and "-", "_", ".",
        "~" appear unchanged.
        An existing tab is reused only on macOS, and only when Google Chrome or Safari
        already has a tab whose URL starts with the target URL (found with a 3-second
        osascript query). On any other platform, or when no such tab exists, a new tab is
        opened with ``webbrowser.open`` on the machine running the server.

        Renders 6 chart sections as inline SVGs assembled into a dark-themed responsive HTML
        page:

          1. Temperature history — two side-by-side panels: nozzle(s), and bed and chamber
             together
          2. Fan speeds — all 4 fans as a full-width step chart
          3. Failure Reading: frame score, lift and time left in minutes over time, in one plot
          4. Failure drivers: spider chart + legend  |  print state pie
          5. Camera view of the plate — the plate as this printer's camera sees it, from the lens fit
             for its model, with the detector's area on it. A printer with no fit gets the words
             "No camera fit for this printer" instead. Not telemetry.
          6. AMS filament remaining bars — one bar per loaded spool from ``get_spool_info``
             (slots and holders that hold no filament are skipped), coloured with the spool
             colour and labelled with its remaining percentage, or "n/a" when the tray
             reports none; shows a "No AMS spool data" placeholder when no spool is loaded or
             the spool lookup fails (logged as a warning)

        Nozzle panel: when the second extruder (tool_1) has reported a nonzero temperature in
        the retained window, the panel overlays two lines on one axes, "Right Nozzle" (T0) and
        "Left Nozzle" (T1), in that legend order, with no spatial left-to-right ordering. That
        data heuristic, not the printer model, selects the dual layout; otherwise a single
        "Nozzle" series is shown.

        History and resets: temperature, fan and event series cover the last 60 minutes and
        are held in memory only, so they start empty at server start. The Failure Reading panel
        holds the most recent 360 records (roughly an hour) and is cleared when the monitor sees
        a new job start (a change into RUNNING or PAUSE from an idle state).
        The print-state pie shows time spent in each gcode_state for the current
        job, including idle time, and resets only when a new job name is seen.

        The Failure Reading and Failure drivers panels come from the failure watch. It judges one
        picture about every 10 s while the printer is RUNNING: not while it is PAUSE, idle, or in a
        preparation or maintenance stage (bed leveling, preheating, filament change, calibration). A
        tick that judged nothing leaves a gap in the reading, never a zero.

        Failure drivers: five arms from the watch's last judged picture (see ``_driver_arms``). With no
        shape, the panel says the state and the reason in words instead. A shape from an earlier job is
        captioned ``past: <job name>, <time>`` in the server's local time. Every shape carries the caption that
        the detector knows a tangle, not its cause.
    """
    log.debug("open_charts: called for name=%s", name)

    # Always render the static file so output_path is stable across restarts.
    html = render_charts_html(name)
    if isinstance(html, dict):
        return html
    out = _chart_file_path(name)
    if out is None:
        return {"error": "unsafe_output_path",
                "detail": f"the dashboard file for printer {name!r} would resolve outside {_CHARTS_DIR} "
                          f"(a symlink at the target path?); nothing was written"}
    # a lone surrogate is written as "?"
    err = _write_private(out, html.encode("utf-8", "replace"), f"the dashboard file for printer {name!r}")
    if err is not None:
        return err

    # Prefer the HTTP URL so the browser auto-refreshes live data every 30s;
    # fall back to the static file:// URL if the API server is not running.
    try:
        from tools.system import get_server_info
        info = get_server_info()
        api_port = info.get("api_port", 0)
    except Exception as exc:
        log.debug("server info unavailable; using the static chart file: %s", type(exc).__name__)
        api_port = 0

    url = f"{public_url.base(api_port)}/api/charts?printer={_q(name)}" if api_port else out.as_uri()

    if not public_url.has_desktop():
        return {"output_path": str(out), "opened": False, "url": url}

    # Reuse an existing browser tab rather than opening a new one each time.
    try:
        from tools.camera import _focus_existing_tab
        focused = _focus_existing_tab(url)
    except Exception as exc:
        log.debug("could not focus an existing chart tab: %s", type(exc).__name__)
        focused = False

    if focused:
        opened = True
        log.info("open_charts: focused existing tab %s", url)
    else:
        opened = webbrowser.open(url)
        log.info("open_charts: opened new tab %s opened=%s", url, opened)

    return {"output_path": str(out), "opened": opened, "url": url}


def _assemble_html(name: str, svgs: list, section_titles: list) -> str:
    """Assemble chart SVGs into a responsive dark-themed HTML page."""
    sections_html = ""
    for i, (title, svg) in enumerate(zip(section_titles, svgs)):
        sections_html += f"""
    <section>
      <h2>{title}</h2>
      <div class="chart-wrap" id="panel-{i}">{svg}</div>
    </section>"""

    ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
    js_name = json.dumps(name).replace("<", "\\u003c")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bambu MCP — {escape(name)} Dashboard</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#0d1117;color:#c9d1d9;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;font-size:14px;line-height:1.5;padding:16px 20px}}
h1{{color:#58a6ff;font-size:1.25rem;margin-bottom:3px}}
.sub{{color:#8b949e;font-size:0.78rem;margin-bottom:20px}}
.status{{display:inline-block;width:8px;height:8px;border-radius:50%;background:#3fb950;margin-right:5px;vertical-align:middle}}
.status.err{{background:#ff7b72}}
section{{background:#161b22;border:1px solid #30363d;border-radius:8px;margin-bottom:14px;overflow:hidden}}
h2{{color:#f0f6fc;font-size:0.82rem;padding:9px 14px;background:#1c2128;border-bottom:1px solid #30363d;margin:0}}
.chart-wrap{{padding:8px;width:100%;overflow-x:hidden}}
.chart-wrap svg{{width:100%;height:auto;display:block}}
</style>
</head>
<body>
<h1>&#x1F4CA; {escape(name)} — Telemetry Dashboard</h1>
<div class="sub"><span class="status" id="dot"></span><span id="ts">Generated {ts_str}</span> &nbsp;·&nbsp; live refresh every 30 s</div>
{sections_html}
<script>
(function(){{
  var printer = (new URLSearchParams(location.search).get('printer')) || {js_name};
  function refresh(){{
    fetch('/api/charts_panels?printer=' + encodeURIComponent(printer))
      .then(function(r){{ return r.json(); }})
      .then(function(d){{
        d.panels.forEach(function(svg, i){{
          var el = document.getElementById('panel-' + i);
          if (el) el.innerHTML = svg;
        }});
        document.getElementById('ts').textContent = 'Updated ' + d.ts;
        document.getElementById('dot').className = 'status';
      }})
      .catch(function(e){{
        console.warn('charts refresh error', e);
        document.getElementById('dot').className = 'status err';
      }});
  }}
  setInterval(refresh, 30000);
}})();
</script>
</body>
</html>"""


def render_charts_html(name: str) -> str | dict:
    """Render and return the full telemetry dashboard HTML for a printer as a string.

    WHEN to use: you need the dashboard page markup itself (this is what the ``/api/charts``
    HTTP route serves) without writing a file or opening a browser.

    Sibling disambiguation: ``open_charts`` renders the same page, writes it to
    ``/tmp/bambu-charts-{name}.html`` (name made file-safe, see ``open_charts`` Returns) and opens it in a
    browser; ``render_charts_panels``
    returns only the SVG panels as JSON for AJAX refresh instead of the full page.

    Args:
        name: Printer name as configured (case-sensitive; see ``get_configured_printers``).

    Returns:
        A ``str`` containing a complete HTML document (six inline-SVG chart sections plus a
        30 s auto-refresh script). The AMS Filament section draws the loaded spools, or a "No
        AMS spool data" placeholder when none is loaded; the camera section is the plate as this
        printer's camera sees it (see ``open_charts`` Notes). The document is VERY LARGE (six inline
        SVGs from 16-inch-wide figures carrying up to an hour of plotted points; several
        hundred KB is typical, estimated rather than measured), so it suits the
        ``/api/charts`` HTTP route or a human-facing consumer; an agent should call
        ``open_charts`` or ``get_monitoring_series`` instead of pulling it into context.
        When no telemetry collector exists for the printer (the printer was not configured when the
        server started) it returns ``{"error": "not_connected"}``.
        It writes no file and opens no browser.

    Notes:
        History windows, reset behavior and health-data timing are the same as described in
        ``open_charts`` Notes.
    """
    from data_collector import data_collector
    from session_manager import session_manager
    from camera import job_monitor as _jm

    raw_data = data_collector.get_all_data(name)
    if raw_data is None:
        return {"error": "not_connected"}

    series_data = raw_data.get("collections") or raw_data
    history        = _jm.get_watch_history(name)
    watch          = _jm.get_watch(name)
    durations      = raw_data.get("gcode_state_durations") or {}
    events         = raw_data.get("events") or []

    tool_1_data = series_data.get("tool_1", {}).get("data", [])
    is_h2d = any(p.get("v", 0) != 0 for p in tool_1_data)

    section_titles = [
        "Temperature History", "Fan Speeds", "Failure Reading",
        "Failure drivers", "Camera Calibration", "AMS Filament",
    ]
    printer = session_manager.get_printer(name)
    svgs = _draw_rows(name, series_data, is_h2d, events, history, watch, durations, _jm._model_name(printer))
    return _assemble_html(name, svgs, section_titles)


def render_charts_panels(name: str) -> dict:
    """Render only the telemetry dashboard SVG panels for a printer, for AJAX refresh.

    WHEN to use: refreshing the dashboard charts in place (this is what the
    ``/api/charts_panels`` HTTP route serves and what the dashboard page polls every 30 s),
    when you do not need the surrounding HTML page.

    Sibling disambiguation: ``render_charts_html`` returns the whole dashboard page as an
    HTML string; ``open_charts`` writes that page to a file and opens it in a browser. This
    tool returns only the six chart SVGs plus a timestamp.

    Args:
        name: Printer name as configured (case-sensitive; see ``get_configured_printers``).

    Returns:
        ``{"panels": [svg, ...], "ts": "YYYY-MM-DD HH:MM:SS"}`` on success. ``panels`` holds
        six inline SVG strings in dashboard order: temperatures, fans, Failure Reading,
        Failure drivers, camera view of the plate (per printer model), AMS filament.
        ``panels[5]`` draws the loaded spools, or the "No AMS spool data" placeholder SVG when
        none is loaded. The payload is
        VERY LARGE (six inline SVG strings; several hundred KB is typical, estimated rather
        than measured). It exists for the dashboard page's own AJAX refresh via
        ``/api/charts_panels``; an agent should use ``open_charts`` or
        ``get_monitoring_series`` instead of pulling it into context. Returns
        ``{"error": "Printer '<name>' not connected"}`` when no telemetry collector exists
        for the printer, i.e. it was not configured when the server started (note the
        message text differs from ``open_charts``, which returns
        ``{"error": "not_connected"}``).

    Notes:
        History windows, reset behavior and health-data timing are the same as described in
        ``open_charts`` Notes.
    """
    from data_collector import data_collector
    from session_manager import session_manager
    from camera import job_monitor as _jm

    raw_data = data_collector.get_all_data(name)
    if raw_data is None:
        return {"error": f"Printer '{name}' not connected"}

    series_data = raw_data.get("collections") or raw_data
    history        = _jm.get_watch_history(name)
    watch          = _jm.get_watch(name)
    durations      = raw_data.get("gcode_state_durations") or {}
    events         = raw_data.get("events") or []

    tool_1_data = series_data.get("tool_1", {}).get("data", [])
    is_h2d = any(p.get("v", 0) != 0 for p in tool_1_data)

    printer = session_manager.get_printer(name)
    panels = _draw_rows(name, series_data, is_h2d, events, history, watch, durations, _jm._model_name(printer))
    return {"panels": panels, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
