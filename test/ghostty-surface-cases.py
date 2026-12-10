#!/usr/bin/env python3
"""Ghostty single-instance: which window each shell is in, asked of Ghostty.

Every Ghostty window opened from the launcher can share one GTK process, so
child_cwd() sees several shells under one pid. The 2026-12-09 reboot on an
Asahi laptop lost all four terminal folders this way. Reading the folder out
of the window title only works for titles that happen to name it, and a
program in the terminal can set the title to anything. lib/ghostty_surfaces.py
asks Ghostty instead, by the GHOSTTY_SURFACE_ID each shell was started with.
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

    def update(self, clients, directory, surfaces):
        return G.update(clients, directory,
                        owner=lambda: 10, live=lambda pid: surfaces,
                        connect=lambda: self.ours, present_fn=self.present,
                        get_option=self.get_option, set_option=self.set_option,
                        active_window=lambda: self.focused)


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

    def test_only_the_new_surface_is_asked_about(self):
        ghostty = FakeGhostty({"0xa1": "0xaaa", "0xb2": "0xbbb"}, "0xaaa")
        ghostty.update(self.clients[:2], self.dir, {"0xa1": "101", "0xb2": "102"})
        later = FakeGhostty({"0xc3": "0xccc"}, "0xaaa")
        got = later.update(self.clients, self.dir, self.surfaces)
        self.assertEqual(later.asked, ["0xc3"])
        self.assertEqual(got["0xccc"], ["0xc3"])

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
                             {"0xa1": "101", "0xb2": "102", "0xd4": "104"})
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
