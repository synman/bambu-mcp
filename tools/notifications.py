"""
tools/notifications.py — Pending alert retrieval for Bambu Lab printers.
"""

from __future__ import annotations

import logging

log = logging.getLogger("bambu_mcp." + __name__)

from notifications import notifications as _notifications


def get_pending_alerts(name: str, clear: bool = True) -> list[dict] | dict:
    """Return the queued state-change alerts for the named printer.

    WHEN to use: poll for high-visibility transitions (job started, finished, failed, paused or
    resumed, active HMS faults appearing or clearing, failure watch changes) since the last call.
    This works in every client. One that supports MCP subscriptions can also listen to
    ``bambu://alerts/<name>`` and call this when it changes.

    Sibling disambiguation: ``get_pending_alerts`` returns the queue of transitions that
    happened since you last read it, and by default empties that queue. ``get_hms_errors``
    returns the HMS entries as they stand right now, each labelled active or Historical, and
    ``get_job_info`` returns the current job's state. Neither of those is a history of changes.

    Args:
        name: Printer name (required).
        clear: If True (default), the pending alert queue is emptied after reading, so each
            alert is returned once. Pass False to peek without consuming.

    Returns:
        A list of alert dicts. An empty list means nothing is queued: no new transitions, or
        another consumer drained the queue first (see Notes). If the printer is not
        connected, ``{"error": "Printer '<name>' not connected"}``.

        Each alert dict has:
          type      -- alert type key. One of: job_started, job_finished, job_failed,
                       job_paused, job_resumed, stage_change, hms_error_new,
                       hms_error_cleared, failure_suspected, failure_cleared, watch_lost,
                       watch_restored, watch_off, light_turned_on, spot_confirmed,
                       spot_unsettled.
          printer   -- printer name string.
          timestamp -- ISO 8601 UTC timestamp when the transition was detected.
          severity  -- "high", "medium", or "low".
          payload   -- type-specific fields (see the table below).

    Notes:
        Alerts are queued in memory (at most 50 per printer, older ones dropped) as printer
        state updates arrive, so none are produced while the MQTT session is paused, and the
        first state seen for a printer after server start produces none. The queue is shared:
        ``GET /api/alerts`` drains it by default and ``DELETE /api/alerts`` clears it, so an
        alert read there is gone here. It is lost on server restart and is not reset when a
        printer session is stopped or restarted.

        Transitions that produce each job alert: job_started on a change to RUNNING from
        IDLE, FINISH, FAILED, SLICING, INIT, PREPARE or an empty state; job_finished on RUNNING or PAUSE to FINISH; job_failed on any change
        into FAILED; job_paused on RUNNING to PAUSE; job_resumed on PAUSE to RUNNING.

        Payload fields by type (what the code currently emits):
          job_started:       subtask_name, gcode_file, plate_num
          job_finished:      the same three, elapsed_min and layer_num
          job_failed:        subtask_name, gcode_file, plate_num
          job_paused:        the same three, stage_id (int, the printer's stage code when it paused; null if
                             the stage is not known), stage_name (the stage's name, e.g.
                             "Paused by user"; "unknown" when there is no stage)
          job_resumed:       subtask_name, gcode_file, plate_num
          stage_change:      stage_id, stage_name, prev_stage_id, prev_stage_name
          hms_error_new:     errors=[{code, description}, ...] (active faults only; description
                             is the decoded HMS message text for that code; "Unknown HMS
                             Error" for a code the HMS catalogue does not list, and "No
                             description in the HMS catalogue" for a code it lists with empty
                             text)
          hms_error_cleared: prev_error_count
          failure_suspected, failure_cleared, watch_lost, watch_restored, watch_off,
          light_turned_on: the same keys for every one of them: run_id, state, reason, stage,
                             detail, lift, print_lift, frame_score, job_name, layer,
                             total_layers, progress_pct. run_id is "unsettled" until the
                             run has its id.
        The job fields are what the printer last reported. subtask_name and gcode_file can be
        "" and plate_num -1 when it has not said.

        stage_change is emitted when the printer enters a new stage other than "no stage" (codes
        -1 and 0), "Printing" (100) and "Completed" (255): pre-print calibration, filament
        operations and pause stages. Stage codes and names come from the printer library (bpm),
        the same ones ``get_job_info`` reports. A stage that simply continues does not alert
        again, and re-entering a stage that alerted less than 30 s ago is suppressed. The
        first stage seen for a printer after server start produces no alert.

        HMS alerts are for ACTIVE faults only. A fault is active by the same rule get_hms_errors
        applies: a device_error (print_error != 0) plus the first device_hms entry. Every other
        device_hms entry is Historical, and a Historical entry never produces hms_error_new or
        hms_error_cleared, however often the telemetry re-sends or drops it. (bpm's raw HMS list
        carries no such label, so a stale code can read severity "Fatal" there and still be
        Historical here.) hms_error_new lists only newly active
        codes, and a code that alerted less than 30 s ago is not alerted again when it flaps
        back in. When it came back after an hms_error_cleared and is still active once those
        30 s are over, the next update raises hms_error_new for it, so a fault that stays never
        ends on "cleared". hms_error_cleared is emitted only after an hms_error_new was raised, and only
        when every active HMS code has cleared; a partial clear is silent, and so is a clear
        that follows only suppressed re-appearances.

        Failure-watch alerts (severity in brackets):
          failure_suspected [high]: the trend over many pictures says this print is failing.
                             Once, until it has cleared.
          failure_cleared [medium]: six judged pictures in a row read low again.
          watch_lost [high]: a running print is no longer watched. reason is one of no_picture,
                             too_dark, same_picture, detector_down, light_off or stale. stale means
                             telemetry arrived and the watch did nothing for over 60 s.
          watch_restored [medium]: six judged pictures in a row after a watch_lost.
          watch_off [low]: nothing watches this job; reason is no_detector or no_camera. Once per job.
          light_turned_on [low]: the monitor turned the chamber light on, by the watch_light
                             preference. Once per job.
          spot_confirmed [high]: a spot check says the marked spot is still on the part after the
                             last look. Its payload is check_id, run_id, what, answer, reason, sheet
                             and seconds_between.
          spot_unsettled [low]: a spot check could not settle a spot on a printer whose bed does not
                             slide, and nothing moved. Same keys as spot_confirmed.

        Each alert carries a type, a severity (high, medium or low) and a type-specific payload.
    """
    from session_manager import session_manager
    printer = session_manager.get_printer(name)
    if printer is None:
        return {"error": f"Printer '{name}' not connected"}
    return _notifications.get_pending(name, clear=clear)
