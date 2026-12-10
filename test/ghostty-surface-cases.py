#!/usr/bin/env python3
"""Ghostty single-instance: which window each shell is in, asked of Ghostty.

Every Ghostty window opened from the launcher can share one GTK process, so
child_cwd() sees several shells under one pid. The 2026-12-09 reboot on an
Asahi laptop lost all four terminal folders this way. Reading the folder out
of the window title only works for titles that happen to name it, and a
program in the terminal can set the title to anything. lib/ghostty_surfaces.py
asks Ghostty instead, by the GHOSTTY_SURFACE_ID each shell was started with.

Asking brings the shell forward in its window, which selects a background tab
or moves the focus to a split. The snapshot timer runs every 30 seconds, so it
must never ask about a shell that shares its window: the Tabs cases below.
"""

from __future__ import annotations

import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import ghostty_surfaces as G  # noqa: E402
import resolve  # noqa: E402

HOME = str(Path.home())
GHOSTTY = "com.mitchellh.ghostty"


def client(address: str, pid: int = 10, klass: str = GHOSTTY) -> dict:
    return {"address": address, "pid": pid, "class": klass, "mapped": True}


class FakeGhostty:
    """present-surface answered the way Hyprland does: an urgent event for the
    surface's window, nothing for the focused one."""

    def __init__(self, windows: dict[str, str], focused: str):
        self.windows = windows          # surface ID -> window address
        self.focused = focused
        self.asked: list[str] = []
        self.option = True
        self.option_calls: list[bool] = []
        self.ours, self.theirs = socket.socketpair()

    def present(self, sid: str) -> bool:
        self.asked.append(sid)
        address = self.windows.get(sid)
        if address and address != self.focused:
            self.theirs.sendall(f"urgent>>{address.removeprefix('0x')}\n".encode())
        return True

    def get_option(self):
        return self.option

    def set_option(self, value: bool) -> bool:
        self.option_calls.append(value)
        self.option = value
        return True

    def update(self, clients, directory, surfaces, age=60.0, everything=False):
        ages = age if isinstance(age, dict) else {}
        return G.update(clients, directory,
                        owner=lambda: 10, live=lambda pid: surfaces,
                        connect=lambda: self.ours, present_fn=self.present,
                        get_option=self.get_option, set_option=self.set_option,
                        active_window=lambda: self.focused,
                        age=lambda pid: ages.get(pid, 60.0 if ages else age),
                        everything=everything)

    def close(self):
        self.ours.close()
        self.theirs.close()


class Mapping(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.surfaces = {"0xa1": "101", "0xb2": "102", "0xc3": "103"}
        self.clients = [client("0xaaa"), client("0xbbb"), client("0xccc")]

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_window_gets_its_own_surface_and_focus_is_left_alone(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb", "0xc3": "0xccc"}, "0xbbb")
        got = ghostty.update(self.clients, self.dir, self.surfaces)
        self.assertEqual(got, {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"], "0xccc": ["0xc3"]})
        # focus_on_activate is switched off for the questions and back on after.
        self.assertEqual(ghostty.option_calls, [False, True])
        self.assertTrue(ghostty.option)
        self.assertEqual(G.load(self.dir), got)

    def test_a_known_desktop_asks_nothing(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb", "0xc3": "0xccc"}, "0xaaa")
        ghostty.update(self.clients, self.dir, self.surfaces)
        again = FakeGhostty({}, "0xaaa")
        got = again.update(self.clients, self.dir, self.surfaces)
        self.assertEqual(again.asked, [])
        self.assertEqual(again.option_calls, [])
        self.assertEqual(got["0xccc"], ["0xc3"])

    def test_one_new_window_with_one_new_shell_needs_no_question(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb"}, "0xaaa")
        ghostty.update(self.clients[:2], self.dir, {"0xa1": "101", "0xb2": "102"})
        later = FakeGhostty({"0xc3": "0xccc"}, "0xaaa")
        got = later.update(self.clients, self.dir, self.surfaces)
        self.assertEqual(later.asked, [])
        self.assertEqual(got["0xccc"], ["0xc3"])

    def test_only_the_new_surfaces_are_asked_about(self):
        FakeGhostty({"0xa1": "0xaaa", "0xd4": "0xddd"}, "0xaaa").update(
            self.clients[:1] + [client("0xddd")], self.dir, {"0xa1": "101", "0xd4": "104"})
        later = FakeGhostty({"0xb2": "0xbbb", "0xc3": "0xccc"}, "0xaaa")
        later.update(self.clients + [client("0xddd")], self.dir,
                     dict(self.surfaces, **{"0xd4": "104"}))
        self.assertEqual(later.asked, ["0xb2", "0xc3"])

    def test_closed_windows_and_shells_leave_the_cache(self):
        FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb", "0xc3": "0xccc"}, "0xaaa").update(
            self.clients, self.dir, self.surfaces)
        got = FakeGhostty({}, "0xaaa").update(
            self.clients[:2], self.dir, {"0xa1": "101", "0xb2": "102"})
        self.assertEqual(got, {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"]})
        self.assertEqual(G.load(self.dir), got)

    def test_a_silent_surface_stays_unplaced_when_the_focused_window_has_one(self):
        FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb"}, "0xaaa").update(
            self.clients[:2], self.dir, {"0xa1": "101", "0xb2": "102"})
        # 0xd4 has no window (a quick terminal): nobody answers for it.
        ghostty = FakeGhostty({}, "0xaaa")
        got = ghostty.update(self.clients[:2], self.dir,
                             {"0xa1": "101", "0xb2": "102", "0xd4": "104"},
                             everything=True)
        self.assertEqual(ghostty.asked, ["0xd4"])
        self.assertEqual(got, {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"]})

    def test_a_focused_window_of_another_program_places_no_silence(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb", "0xc3": "0xccc"}, "0xfff")
        ghostty.windows["0xc3"] = None
        got = ghostty.update(self.clients, self.dir, self.surfaces)
        self.assertNotIn("0xc3", [s for sids in got.values() for s in sids])

    def test_one_window_needs_no_question(self):
        ghostty = FakeGhostty({}, "0xaaa")
        got = ghostty.update(self.clients[:1], self.dir, {"0xa1": "101", "0xb2": "102"})
        self.assertEqual(ghostty.asked, [])
        self.assertEqual(got, {"0xaaa": ["0xa1", "0xb2"]})

    def test_an_unreadable_option_means_no_question_and_no_change(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa"}, "0xaaa")
        ghostty.option = None
        ghostty.update(self.clients, self.dir, self.surfaces)
        self.assertEqual(ghostty.asked, [])
        self.assertEqual(ghostty.option_calls, [])

    def test_the_option_comes_back_even_when_asking_fails(self):
        ghostty = FakeGhostty({}, "0xaaa")
        def broken(sid):
            raise RuntimeError("D-Bus went away")
        with self.assertRaises(RuntimeError):
            G.update(self.clients, self.dir, owner=lambda: 10,
                     live=lambda pid: self.surfaces, connect=lambda: ghostty.ours,
                     present_fn=broken, get_option=ghostty.get_option,
                     set_option=ghostty.set_option, active_window=lambda: "0xaaa")
        self.assertEqual(ghostty.option_calls, [False, True])

    def test_windows_of_another_ghostty_process_are_left_out(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa"}, "0xaaa")
        got = ghostty.update([client("0xaaa", pid=99), client("0xbbb", pid=99)],
                             self.dir, self.surfaces)
        self.assertEqual(got, {})
        self.assertEqual(ghostty.asked, [])


class Tabs(unittest.TestCase):
    """A tab or a split shares its window with another shell. The timer never
    asks about one; OMASESSION_GHOSTTY_SURFACES=all does, on request."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.two = [client("0xaaa"), client("0xbbb")]
        self.ghosts: list[FakeGhostty] = []
        self.ghost({"0xa1": "0xaaa", "0xb2": "0xbbb"}).update(
            self.two, self.dir, {"0xa1": "101", "0xb2": "102"})

    def tearDown(self):
        for ghost in self.ghosts:
            ghost.close()
        self.tmp.cleanup()

    def ghost(self, windows, focused="0xaaa"):
        ghost = FakeGhostty(windows, focused)
        self.ghosts.append(ghost)
        return ghost

    def test_a_new_tab_is_kept_aside_and_never_asked_about(self):
        tab = {"0xa1": "101", "0xb2": "102", "0xe5": "105"}
        for _ in range(2):
            ghost = self.ghost({"0xe5": "0xbbb"})
            got = ghost.update(self.two, self.dir, tab)
            self.assertEqual(ghost.asked, [])
            self.assertEqual(ghost.option_calls, [])
        self.assertEqual(got, {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"]})
        self.assertEqual(G.load_state(self.dir)[1], ["0xe5"])

    def test_a_kept_tab_does_not_block_the_next_new_window(self):
        tab = {"0xa1": "101", "0xb2": "102", "0xe5": "105"}
        self.ghost({}).update(self.two, self.dir, tab)
        ghost = self.ghost({"0xc3": "0xccc"})
        got = ghost.update(self.two + [client("0xccc")], self.dir,
                           dict(tab, **{"0xc3": "103"}))
        self.assertEqual(ghost.asked, [])
        self.assertEqual(got["0xccc"], ["0xc3"])
        self.assertEqual(G.load_state(self.dir)[1], ["0xe5"])

    def test_two_new_windows_next_to_a_kept_tab_are_asked_about_alone(self):
        tab = {"0xa1": "101", "0xb2": "102", "0xe5": "105"}
        self.ghost({}).update(self.two, self.dir, tab)
        ghost = self.ghost({"0xc3": "0xccc", "0xd4": "0xddd", "0xe5": "0xbbb"})
        got = ghost.update(self.two + [client("0xccc"), client("0xddd")], self.dir,
                           dict(tab, **{"0xc3": "103", "0xd4": "104"}))
        self.assertEqual(ghost.asked, ["0xc3", "0xd4"])
        self.assertEqual((got["0xccc"], got["0xddd"]), (["0xc3"], ["0xd4"]))

    def test_a_new_window_and_a_new_tab_together_ask_nothing(self):
        # Two new shells, one new window: one of them is a tab, and asking
        # about the wrong one would select it.
        ghost = self.ghost({"0xc3": "0xccc", "0xe5": "0xbbb"})
        got = ghost.update(self.two + [client("0xccc")], self.dir,
                           {"0xa1": "101", "0xb2": "102", "0xc3": "103", "0xe5": "105"})
        self.assertEqual(ghost.asked, [])
        self.assertNotIn("0xccc", got)
        self.assertEqual(G.load_state(self.dir)[1], [])

    def test_a_new_window_with_two_tabs_asks_nothing(self):
        ghost = self.ghost({"0xc3": "0xccc", "0xc4": "0xccc"})
        got = ghost.update(self.two + [client("0xccc")], self.dir,
                           {"0xa1": "101", "0xb2": "102", "0xc3": "103", "0xc4": "104"})
        self.assertEqual(ghost.asked, [])
        self.assertNotIn("0xccc", got)

    def test_a_young_shell_waits_for_the_next_save(self):
        surfaces = {"0xa1": "101", "0xb2": "102", "0xe5": "105"}
        ghost = self.ghost({})
        ghost.update(self.two, self.dir, surfaces, age={"105": 0.3})
        self.assertEqual(G.load_state(self.dir)[1], [])
        # Its window shows up by the next save, and it is that window's only shell.
        ghost = self.ghost({})
        got = ghost.update(self.two + [client("0xeee")], self.dir, surfaces)
        self.assertEqual(ghost.asked, [])
        self.assertEqual(got["0xeee"], ["0xe5"])

    def test_a_window_that_lost_its_shell_next_to_a_kept_tab_asks_nothing(self):
        # 0xbbb's placed shell closed; its kept tab 0xe5 may be what is left,
        # or 0xe5 may belong to 0xaaa. 0xc3 may be in 0xbbb or in 0xccc.
        self.ghost({}).update(self.two, self.dir, {"0xa1": "101", "0xb2": "102", "0xe5": "105"})
        ghost = self.ghost({"0xc3": "0xccc", "0xf6": "0xbbb"})
        ghost.update(self.two + [client("0xccc")], self.dir,
                     {"0xa1": "101", "0xe5": "105", "0xc3": "103", "0xf6": "106"})
        self.assertEqual(ghost.asked, [])

    def test_all_asks_about_tabs_on_request(self):
        tab = {"0xa1": "101", "0xb2": "102", "0xe5": "105"}
        self.ghost({}).update(self.two, self.dir, tab)
        ghost = self.ghost({"0xe5": "0xbbb"})
        got = ghost.update(self.two, self.dir, tab, everything=True)
        self.assertEqual(ghost.asked, ["0xe5"])
        self.assertEqual(got["0xbbb"], ["0xb2", "0xe5"])
        self.assertEqual(G.load_state(self.dir)[1], [])
        self.assertEqual(ghost.option_calls, [False, True])

    def test_a_cache_written_before_extras_still_loads(self):
        G.store({"0xaaa": ["0xa1"]}, self.dir)
        self.assertEqual(G.load_state(self.dir), ({"0xaaa": ["0xa1"]}, []))


class ShellAge(unittest.TestCase):
    def test_this_process_has_an_age(self):
        seconds = G.shell_age(__import__("os").getpid())
        self.assertIsNotNone(seconds)
        self.assertGreaterEqual(seconds, 0)

    def test_a_missing_process_has_none(self):
        self.assertIsNone(G.shell_age(2 ** 22 + 12345))


class EventsCases(unittest.TestCase):
    def test_urgent_for_a_wanted_window_only(self):
        a, b = socket.socketpair()
        b.sendall(b"activewindowv2>>aaa\nurgent>>fff\nurgent>>bbb\n")
        self.assertEqual(G.Events(a).urgent({"0xbbb"}, 0.2), "0xbbb")

    def test_no_answer_times_out(self):
        a, _b = socket.socketpair()
        self.assertIsNone(G.Events(a).urgent({"0xbbb"}, 0.05))


def fake_tree(shells: dict[str, str], surfaces: dict[str, str]):
    """One terminal pid (10) with one zsh child per entry."""
    children = lambda pid: list(shells) if str(pid) == "10" else []
    comm = lambda pid: "zsh" if pid in shells else "ghostty"
    real = resolve.os.readlink
    def readlink(path):
        part = str(path).split("/")
        return shells[part[2]] if len(part) > 3 and part[2] in shells else real(path)
    return (patch.object(resolve, "_children", side_effect=children),
            patch.object(resolve, "_comm", side_effect=comm),
            patch.object(resolve.os, "readlink", side_effect=readlink),
            patch.object(G, "surface_of", side_effect=lambda pid: surfaces.get(str(pid))))


class ChildCwd(unittest.TestCase):
    SHELLS = {"11": f"{HOME}/personal/github/pc-tenant",
              "12": f"{HOME}/open-source/github/pi-subagents-tintinweb",
              "13": f"{HOME}/.omarchy"}
    SURFACES = {"11": "0xa1", "12": "0xb2", "13": "0xc3"}

    def cwd(self, address: str, cache: dict[str, list[str]]):
        with tempfile.TemporaryDirectory() as tmp:
            G.store(cache, Path(tmp))
            patches = fake_tree(self.SHELLS, self.SURFACES)
            with patch.dict("os.environ", {"OMASESSION_STATE_DIR": tmp}), \
                 patches[0], patches[1], patches[2], patches[3]:
                return resolve.child_cwd(10, address)

    def test_the_windows_own_shell(self):
        cache = {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"], "0xccc": ["0xc3"]}
        self.assertEqual(self.cwd("0xccc", cache),
                         (f"{HOME}/.omarchy", "shell of this window's Ghostty surface"))
        self.assertEqual(self.cwd("0xaaa", cache)[0], f"{HOME}/personal/github/pc-tenant")

    def test_an_unmapped_window_is_not_guessed(self):
        cwd, why = self.cwd("0xddd", {"0xaaa": ["0xa1"]})
        self.assertIsNone(cwd)
        self.assertIn("cannot tell which one", why)

    def test_two_terminals_of_one_window_in_different_folders_refuse(self):
        cwd, why = self.cwd("0xaaa", {"0xaaa": ["0xa1", "0xb2"]})
        self.assertIsNone(cwd)
        self.assertIn("2 terminals in this window", why)

    def test_the_title_plays_no_part(self):
        # The window that started this: an app title ending in a folder name.
        cwd, _ = self.cwd("", {})
        self.assertIsNone(cwd)


if __name__ == "__main__":
    unittest.main()
