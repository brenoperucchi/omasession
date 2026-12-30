"""Putting scrolling columns back in their saved order, against a fake compositor."""

from __future__ import annotations

import io
import re
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import replay  # noqa: E402
import scrolling_layout as S  # noqa: E402
from tiled_layout import LayoutResult  # noqa: E402

A, B, C, D = (frozenset({a}) for a in ("0xa", "0xb", "0xc", "0xd"))


class OrderCases(unittest.TestCase):
    def test_swaps_turn_one_order_into_the_other(self) -> None:
        live, target = [A, B, C, D], [B, D, A, C]
        moves = S.swaps(live, target)
        self.assertEqual(moves, [(B, 1), (D, 2)])
        for column, steps in moves:
            for _ in range(steps):
                at = live.index(column)
                live[at - 1], live[at] = live[at], live[at - 1]
        self.assertEqual(live, target)

    def test_an_order_that_is_right_needs_no_swap(self) -> None:
        self.assertEqual(S.swaps([A, B], [A, B]), [])

    def test_unknown_columns_keep_their_slot(self) -> None:
        self.assertEqual(S.saved_order([A, B, C, D], {"0xa": (9, 0), "0xc": (1, 0), "0xd": (5, 0)}),
                         [C, B, D, A])


class RestoreCases(unittest.TestCase):
    def setUp(self) -> None:
        self.layout = "scrolling"
        self.direction = "right"
        self.tape = ["0xa", "0xb", "0xc"]   # live columns, in the order of the tape
        self.groups: dict[str, list[str]] = {}
        self.changes: dict[str, dict] = {}
        self.front: dict[str, tuple[str, bool]] = {}
        self.focused: list[str] = []
        self.scripts = 0
        self.obey = True
        self.reverse = False                # a workspace rule with the opposite direction
        self.shown: list[str] = []
        self.other = {"id": 6, "name": "6"}  # what the workspace's monitor shows
        self.enterContext(patch.object(S, "query", side_effect=self.query))
        self.enterContext(patch.object(S, "option", side_effect=lambda _: {"str": self.direction}))
        self.enterContext(patch.object(S, "read_state", side_effect=lambda addresses, _: {
            a: self.front[a] for a in addresses if a in self.front}))
        self.enterContext(patch.object(S.time, "sleep"))
        self.enterContext(patch.object(S.time, "monotonic", side_effect=iter(range(1000))))

    def query(self, command: str):
        if command == "workspaces":
            return [{"id": 3, "tiledLayout": self.layout, "monitor": "M2"},
                    {"name": "special:magic", "tiledLayout": self.layout, "monitor": "M1"}]
        if command == "monitors":
            return [{"name": "M1", "activeWorkspace": {"id": 1}}, {"name": "M2", "activeWorkspace": self.other}]
        if command == "activewindow":
            return {"address": "0xf"}
        if command == "activeworkspace":
            return {"id": 1}
        if command == "cursorpos":
            return {"x": 5, "y": 6}
        axis, sign = S.DIRECTIONS[self.direction]
        found = []
        for slot, head in enumerate(self.tape):
            for address in self.groups.get(head, [head]):
                at = [10, 10]
                at[axis] = sign * slot * 400 - 300
                found.append({"address": address, "mapped": True, "floating": False, "at": at,
                              "workspace": {"id": 3}, "grouped": self.groups.get(head, []),
                              **self.changes.get(address, {})})
        return found

    def hypr(self, code: str) -> str:
        """Carry out the script the way Hyprland does: swapcol wraps around."""
        self.scripts += 1
        code = re.sub(r"\\(\d{3})", lambda m: chr(int(m[1])), code)  # replay.lua's escapes
        self.shown += re.findall(r'focus\(\{workspace="?([^"}]+)', code)
        if self.obey:
            for address, swap in re.findall(r'focus\(\{window="address:(0x\w+)"|(swapcol [lr])', code):
                if address:
                    self.focused.append(address)
                    continue
                head = next(h for h in self.tape
                            if self.focused[-1] in self.groups.get(h, [h]))
                at = self.tape.index(head)
                to = (at + (1 if (swap == "swapcol r") != self.reverse else -1)) % len(self.tape)
                self.tape[to], self.tape[at] = self.tape[at], self.tape[to]
        return "omasession-layout-ok"

    def restore(self, saved: dict[str, int], **extra):
        axis, _ = S.DIRECTIONS[self.direction]
        specs = []
        for address, place in saved.items():
            position = [44, 44]
            position[axis] = place
            specs.append({"workspace": "3", "position": position, "_restored_address": address, **extra})
        out = io.StringIO()
        with redirect_stdout(out):
            result, handled = S.restore_scrolling(specs, self.hypr, replay.lua)
        return result, handled, out.getvalue()

    def test_columns_return_to_their_saved_order_in_every_direction(self) -> None:
        for direction, saved in (("right", (3, 1, 2)), ("down", (3, 1, 2)),
                                 ("left", (-3, -1, -2)), ("up", (-3, -1, -2))):
            self.direction, self.tape = direction, ["0xa", "0xb", "0xc"]
            result, handled, _ = self.restore(dict(zip(("0xa", "0xb", "0xc"), saved)))
            self.assertEqual(self.tape, ["0xb", "0xc", "0xa"], direction)
            self.assertEqual((result.restored, result.failed, handled), (3, 0, {"3"}))
            self.assertEqual(self.focused[-1], "0xf")

    def test_an_order_that_is_right_is_left_alone(self) -> None:
        result, _, log = self.restore({"0xa": -900, "0xb": 0, "0xc": 900})
        self.assertEqual((self.scripts, result.failed), (0, 0))
        self.assertIn("already in order", log)

    def test_a_window_opened_during_the_restore_keeps_its_slot(self) -> None:
        self.tape = ["0xa", "0xe", "0xb"]
        self.restore({"0xa": 2, "0xb": 1})
        self.assertEqual(self.tape, ["0xb", "0xe", "0xa"])

    def test_a_moved_tab_group_keeps_its_front_tab(self) -> None:
        self.groups = {"0xc": ["0xc", "0xc2"]}
        self.front = {"0xc": ("0xc2", False), "0xc2": ("0xc2", False)}
        self.restore({"0xa": 2, "0xb": 3, "0xc": 1, "0xc2": 1})
        self.assertEqual(self.tape, ["0xc", "0xa", "0xb"])
        self.assertEqual(self.focused, ["0xc2", "0xf"] * 2)

    def test_the_other_monitor_shows_its_workspace_again(self) -> None:
        self.restore({"0xa": 3, "0xb": 2, "0xc": 1})
        self.assertEqual(set(self.shown), {"6"})
        self.shown, self.tape = [], ["0xa", "0xb", "0xc"]
        self.other = {"id": -1337, "name": "mail"}
        self.restore({"0xa": 3, "0xb": 2, "0xc": 1})
        self.assertEqual(set(self.shown), {"name:mail"})

    def test_a_workspace_with_its_own_direction_is_left_alone(self) -> None:
        self.reverse = True
        result, _, log = self.restore({"0xa": 2, "0xb": 3, "0xc": 1})
        self.assertEqual(self.tape, ["0xa", "0xb", "0xc"])
        self.assertEqual((result.skipped, result.failed), (1, 0))
        self.assertIn("did not move the column as expected", log)

    def test_what_a_swap_could_get_wrong_is_skipped(self) -> None:
        saved = {"0xa": 3, "0xb": 2, "0xc": 1}
        cases = {
            "stacked": ({"0xb": {"at": [-300, 500]}}, {}),
            "a window is fullscreen": ({"0xb": {"fullscreen": 2}}, {}),
            "the snapshot has a fullscreen": ({}, {"fullscreen": True}),
        }
        for reason, (self.changes, extra) in cases.items():
            result, handled, log = self.restore(saved, **extra)
            self.assertIn(reason, log)
            self.assertEqual((self.scripts, result.skipped, result.failed, handled), (0, 1, 0, {"3"}))
        self.changes, self.groups = {}, {"0xc": ["0xc", "0xc2"]}
        self.assertIn("front tab", self.restore(saved)[2])
        self.assertEqual(self.scripts, 0)

    def test_an_order_that_did_not_change_is_left_unchanged(self) -> None:
        self.obey = False
        result, _, log = self.restore({"0xa": 3, "0xb": 2, "0xc": 1})
        self.assertEqual((result.skipped, result.restored), (1, 0))
        self.assertIn("did not move the column as expected", log)

    def test_other_layouts_are_left_to_their_own_restore(self) -> None:
        self.layout = "dwindle"
        result, handled, log = self.restore({"0xa": 3, "0xb": 2, "0xc": 1})
        self.assertEqual((handled, self.scripts, result.skipped, log), (set(), 0, 0, ""))

    def test_one_window_or_floating_ones_ask_nothing(self) -> None:
        self.restore({"0xa": 3})
        self.restore({"0xa": 3, "0xb": 2}, floating=True)
        S.query.assert_not_called()


class ReplayCases(unittest.TestCase):
    def main(self, result: LayoutResult) -> tuple[int, list[dict], list[dict]]:
        specs = [{"app_id": "foot", "workspace": ws} for ws in ("3", "3", "4", "4")]
        path = Path(__file__)
        with patch.object(sys, "argv", ["replay.py", str(path)]), \
             patch.object(replay, "load_pair", return_value=(specs, [], path)), \
             patch.object(replay.restore_log, "context_lines", return_value=[]), \
             patch.object(replay, "mapped", return_value=[]), \
             patch.object(replay, "release_parked", return_value=0), \
             patch.object(replay, "restore_order_enabled", return_value=False), \
             patch.object(replay, "restore", return_value=True), \
             patch.object(replay, "restore_scrolling", return_value=(result, {"3"})) as scrolling, \
             patch.object(replay, "restore_tiled", return_value=LayoutResult()) as tiled, \
             redirect_stdout(io.StringIO()):
            return replay.main(), scrolling.call_args.args[0], tiled.call_args.args[0]

    def test_scrolling_workspaces_are_not_passed_to_the_dwindle_rebuild(self) -> None:
        code, scrolling, tiled = self.main(LayoutResult())
        self.assertEqual(code, 0)
        self.assertEqual([w["workspace"] for w in scrolling], ["3", "3", "4", "4"])
        self.assertEqual([w["workspace"] for w in tiled], ["4", "4"])

    def test_a_failed_order_is_a_partial_restore(self) -> None:
        self.assertEqual(self.main(LayoutResult(failed=1))[0], 2)


if __name__ == "__main__":
    unittest.main()
