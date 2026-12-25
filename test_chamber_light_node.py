"""The chamber light node switch: one node alone, all nodes as before, and every refusal.

Uses a fake printer that records what was sent. Nothing touches a printer or the network.
Every test that calls the tool checks that the library's CHAMBER_LIGHT_TOGGLE dict is unchanged,
and restores it in a finally block, so one failing test cannot make a later test lie.

Run directly (no pytest needed):  .venv/bin/python3 test_chamber_light_node.py
"""

import copy
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bpm.bambucommands import CHAMBER_LIGHT_TOGGLE  # noqa: E402

from tools import climate  # noqa: E402

NODES = ("chamber_light", "chamber_light2", "column_light")


class FakePrinter:
    """Records every publish: send_anything texts and light_state assignments."""

    def __init__(self, fail: bool = False):
        self.sent: list[str] = []
        self.light_sets: list[bool] = []
        self.fail = fail

    def send_anything(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("mqtt down")
        self.sent.append(text)

    @property
    def light_state(self) -> bool:
        return False

    @light_state.setter
    def light_state(self, value: bool) -> None:
        self.light_sets.append(value)


def _with_printer(printer, fn):
    """Run fn with session_manager.get_printer returning printer; restore it afterwards."""
    keep = climate.session_manager.get_printer
    try:
        climate.session_manager.get_printer = lambda n: printer
        return fn()
    finally:
        climate.session_manager.get_printer = keep


def _restore_toggle(snapshot: dict) -> None:
    """Put the library's toggle dict back exactly as the snapshot holds it."""
    CHAMBER_LIGHT_TOGGLE.clear()
    CHAMBER_LIGHT_TOGGLE.update(copy.deepcopy(snapshot))


def test_no_node_with_permission_uses_light_state_setter_and_today_text():
    before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
    try:
        for on in (True, False):
            printer = FakePrinter()
            result = _with_printer(printer, lambda: climate.set_chamber_light("P1", on, user_permission=True))
            state = "on" if on else "off"
            assert printer.light_sets == [on], (on, printer.light_sets)
            assert printer.sent == [], (on, printer.sent)
            assert result == f"Chamber light turned {state} on 'P1'.", result
        assert CHAMBER_LIGHT_TOGGLE == before, CHAMBER_LIGHT_TOGGLE
    finally:
        _restore_toggle(before)


def test_each_node_on_and_off_sends_one_message_naming_that_node():
    for node in NODES:
        for on in (True, False):
            printer = FakePrinter()
            before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
            try:
                result = _with_printer(
                    printer,
                    lambda: climate.set_chamber_light("P1", on, user_permission=True, node=node),
                )
                assert len(printer.sent) == 1, (node, on, printer.sent)
                assert printer.light_sets == [], (node, on)
                message = json.loads(printer.sent[0])
                expected = copy.deepcopy(before)
                expected["system"]["led_node"] = node
                expected["system"]["led_mode"] = "on" if on else "off"
                assert message == expected, (node, on, message)
                assert message["system"]["command"] == "ledctrl"
                assert message["system"]["led_node"] == node
                state = "on" if on else "off"
                assert result == f"Chamber light node '{node}' turned {state} on 'P1'.", result
                assert CHAMBER_LIGHT_TOGGLE == before, (node, on, CHAMBER_LIGHT_TOGGLE)
            finally:
                _restore_toggle(before)


def test_node_call_leaves_toggle_dict_unchanged_for_every_node_and_state():
    before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
    try:
        for node in NODES:
            for on in (False, True):
                printer = FakePrinter()
                _with_printer(
                    printer,
                    lambda: climate.set_chamber_light("P1", on, user_permission=True, node=node),
                )
                assert len(printer.sent) == 1, (node, on, printer.sent)
                assert CHAMBER_LIGHT_TOGGLE == before, (node, on, CHAMBER_LIGHT_TOGGLE)
    finally:
        _restore_toggle(before)


def test_without_permission_nothing_is_sent_for_no_node_or_a_node():
    before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
    try:
        printer = FakePrinter()
        no_node = _with_printer(printer, lambda: climate.set_chamber_light("P1", True))
        assert no_node.startswith("Error: user_permission must be True"), no_node
        assert "all of the printer's chamber lights" in no_node, no_node
        assert printer.sent == [] and printer.light_sets == [], (printer.sent, printer.light_sets)

        one = _with_printer(
            printer,
            lambda: climate.set_chamber_light("P1", False, node="chamber_light2"),
        )
        assert "This would turn the printer's chamber_light2 light on or off." in one, one
        assert printer.sent == [] and printer.light_sets == [], (printer.sent, printer.light_sets)
        assert CHAMBER_LIGHT_TOGGLE == before, CHAMBER_LIGHT_TOGGLE
    finally:
        _restore_toggle(before)


def test_bad_node_is_refused_before_permission_and_nothing_is_sent():
    before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
    try:
        for bad in ("lamp", "CHAMBER_LIGHT", " chamber_light"):
            for permission in (False, True):
                for on in (False, True):
                    printer = FakePrinter()
                    result = _with_printer(
                        printer,
                        lambda: climate.set_chamber_light("P1", on, user_permission=permission, node=bad),
                    )
                    assert result.startswith(
                        "Error: node is one of chamber_light, chamber_light2, column_light"
                    ), result
                    assert printer.sent == [] and printer.light_sets == [], (bad, permission, on)
        assert CHAMBER_LIGHT_TOGGLE == before, CHAMBER_LIGHT_TOGGLE
    finally:
        _restore_toggle(before)


def test_no_printer_gives_no_printer_answer_and_sends_nothing():
    before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
    try:
        for node in ("", "column_light"):
            for on in (False, True):
                result = _with_printer(
                    None,
                    lambda: climate.set_chamber_light("P1", on, user_permission=True, node=node),
                )
                assert result == "Error: Printer 'P1' not connected.", (node, on, result)
        assert CHAMBER_LIGHT_TOGGLE == before, CHAMBER_LIGHT_TOGGLE
    finally:
        _restore_toggle(before)


def test_send_failure_is_reported_in_error_form_not_raised():
    before = copy.deepcopy(CHAMBER_LIGHT_TOGGLE)
    try:
        printer = FakePrinter(fail=True)
        result = _with_printer(
            printer,
            lambda: climate.set_chamber_light("P1", False, user_permission=True, node="chamber_light"),
        )
        assert result == "Error setting chamber light node 'chamber_light' on 'P1': mqtt down", result
        assert printer.light_sets == [], printer.light_sets
        assert CHAMBER_LIGHT_TOGGLE == before, CHAMBER_LIGHT_TOGGLE
    finally:
        _restore_toggle(before)


if __name__ == "__main__":
    import traceback

    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and isinstance(fn, types.FunctionType):
            try:
                fn()
                print(f"ok   {name}")
            except Exception:
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
