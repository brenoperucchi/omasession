#!/usr/bin/env python3
"""Ghostty's manual surface probe and per-save directory lookup."""

from __future__ import annotations

import io
import json
import signal
import socket
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import ghostty_surfaces as G  # noqa: E402
import resolve  # noqa: E402

HOME = str(Path.home())
GHOSTTY = "com.mitchellh.ghostty"


def client(address: str, pid: int = 10, klass: str = GHOSTTY) -> dict:
    return {"address": address, "pid": pid, "class": klass, "mapped": True}


class ProbeCases(unittest.TestCase):
    def setUp(self):
        self.ours, self.theirs = socket.socketpair()
        self.addCleanup(self.ours.close)
        self.addCleanup(self.theirs.close)
        self.active = "0xddd"
        self.clients = [client("0xaaa"), client("0xbbb"), client("0xccc")]
        self.surfaces = {"0xa1", "0xb2", "0xc3"}
        self.enterContext(patch.object(G, "bus_owner", return_value=(":1.7", 10)))
        self.enterContext(patch.object(G, "live_surfaces", side_effect=lambda _: self.surfaces))
        self.enterContext(patch.object(G, "event_socket", return_value=self.ours))
        self.enterContext(patch.object(G, "active_window", side_effect=lambda: self.active))
        self.focus = self.enterContext(patch.object(G, "focus_window", side_effect=self.focus_window))
        self.present = self.enterContext(patch.object(G, "present"))
        self.enterContext(patch.object(G, "ANSWER_TIMEOUT", 0.025))

    def focus_window(self, address):
        self.active = address
        self.theirs.sendall(f"activewindowv2>>{address[2:]}\n".encode())
        return True

    def test_accepts_positive_focus_and_urgency_events_and_restores_focus(self):
        def present(_name, sid):
            if sid == "0xa1":
                self.focus_window("0xaaa")
            elif sid == "0xb2":
                self.theirs.sendall(b"urgent>>0xbbb\n")
            else:
                self.focus_window("0xccc")
            return True

        self.present.side_effect = present
        self.assertEqual(G.map_surfaces(self.clients),
                         {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"], "0xccc": ["0xc3"]})
        self.focus.assert_called_once_with("0xddd")
        self.assertTrue(all(call.args[0] == ":1.7" for call in self.present.call_args_list))

    def test_failed_dbus_call_never_assigns_a_surface_to_the_focused_window(self):
        self.active = "0xaaa"
        self.present.return_value = False

        self.assertEqual(G.map_surfaces(self.clients), {})
        self.present.assert_called_once_with(":1.7", "0xa1")
        self.focus.assert_not_called()

    def test_dbus_ack_without_an_event_does_not_map_the_surface(self):
        self.active = "0xaaa"
        self.present.return_value = True

        self.assertEqual(G.map_surfaces(self.clients), {})
        self.assertEqual([call.args[1] for call in self.present.call_args_list], ["0xa1", "0xa1"])
        self.assertEqual([call.args[0] for call in self.focus.call_args_list], ["0xbbb", "0xaaa"])

    def test_silent_focused_surface_is_mapped_only_after_a_positive_retry(self):
        self.active = "0xaaa"
        self.surfaces = {"0xa1"}

        def present(_name, _sid):
            if self.active != "0xaaa":
                self.focus_window("0xaaa")
            return True

        self.present.side_effect = present
        self.assertEqual(G.map_surfaces(self.clients), {"0xaaa": ["0xa1"]})
        self.focus.assert_called_once_with("0xbbb")

    def test_conflicting_events_do_not_map_the_surface(self):
        def present(_name, _sid):
            self.theirs.sendall(b"activewindowv2>>aaa\nurgent>>0xbbb\n")
            return True

        self.present.side_effect = present
        self.assertEqual(G.map_surfaces(self.clients), {})
        self.present.assert_called_once()

    def test_window_of_a_different_process_is_not_assigned(self):
        self.clients = [client("0xaaa"), client("0xbbb", pid=99)]

        def present(_name, _sid):
            self.theirs.sendall(b"urgent>>bbb\n")
            return True

        self.present.side_effect = present
        self.assertEqual(G.map_surfaces(self.clients), {})
        self.present.assert_called_once()

    def test_stale_pre_probe_event_is_discarded(self):
        self.theirs.sendall(b"urgent>>aaa\n")
        self.present.return_value = True

        self.assertEqual(G.map_surfaces(self.clients), {})
        self.present.assert_called_once()

    def test_partial_probe_keeps_prior_positive_observations(self):
        def present(_name, sid):
            if sid == "0xa1":
                self.theirs.sendall(b"urgent>>aaa\n")
            return True

        self.present.side_effect = present
        self.assertEqual(G.map_surfaces(self.clients), {"0xaaa": ["0xa1"]})
        self.assertEqual([call.args[1] for call in self.present.call_args_list], ["0xa1", "0xb2"])

    def test_sigterm_during_manual_probe_restores_focus(self):
        def present(_name, _sid):
            self.focus_window("0xaaa")
            signal.raise_signal(signal.SIGTERM)
            self.fail("SIGTERM did not interrupt the probe")

        self.present.side_effect = present
        handler = signal.signal(signal.SIGTERM, G._interrupt)
        try:
            with self.assertRaises(SystemExit) as stopped:
                G.map_surfaces(self.clients)
        finally:
            signal.signal(signal.SIGTERM, handler)

        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.focus.assert_called_once_with("0xddd")


class InputCases(unittest.TestCase):
    def test_map_requires_explicit_action_and_valid_client_json(self):
        with patch.object(G, "map_surfaces") as probe, redirect_stderr(io.StringIO()):
            self.assertEqual(G.main(["ghostty_surfaces.py"]), 2)
            with patch.object(sys, "stdin", io.StringIO('{"address":"0x1"}')):
                self.assertEqual(G.main(["ghostty_surfaces.py", "map"]), 2)
        probe.assert_not_called()

    def test_map_writes_only_the_current_probe_as_json(self):
        with patch.object(sys, "stdin", io.StringIO("[]")), redirect_stdout(io.StringIO()) as out, \
             patch.object(G, "map_surfaces", return_value={"0x1": ["0xa"]}) as probe:
            self.assertEqual(G.main(["ghostty_surfaces.py", "map"]), 0)
        probe.assert_called_once_with([])
        self.assertEqual(json.loads(out.getvalue()), {"0x1": ["0xa"]})

    def test_uses_the_unique_name_for_the_probed_owners_pid(self):
        with patch.object(G, "_command", side_effect=["(':1.216',)\n", "(uint32 1234,)\n"]) as command:
            self.assertEqual(G.bus_owner(), (":1.216", 1234))
        self.assertEqual([call.args[-1] for call in command.call_args_list],
                         [G.BUS_NAME, ":1.216"])

    def test_probe_map_accepts_only_surface_ids(self):
        with patch.dict("os.environ", {G.MAP_ENV: '{"0xabc":["0xa",6,"unknown"],"0xb":"0xc"}'}):
            self.assertEqual(G.surfaces_of_window("0xabc"), ["0xa"])
            self.assertEqual(G.surfaces_of_window("0xb"), [])
        with patch.dict("os.environ", {G.MAP_ENV: "garbage"}):
            self.assertEqual(G.surfaces_of_window("0xabc"), [])
        with patch.dict("os.environ", {G.MAP_ENV: " " * (G.MAX_MAP_BYTES + 1)}):
            self.assertEqual(G.surfaces_of_window("0xabc"), [])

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

    def cwd(self, address: str, mapping: dict[str, list[str]]):
        patches = fake_tree(self.SHELLS, self.SURFACES)
        with patch.dict("os.environ", {G.MAP_ENV: json.dumps(mapping)}), \
             patches[0], patches[1], patches[2], patches[3]:
            return resolve.child_cwd(10, address)

    def test_the_windows_own_shell(self):
        mapping = {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"], "0xccc": ["0xc3"]}
        self.assertEqual(self.cwd("0xccc", mapping),
                         (f"{HOME}/.omarchy", "shell of this window's Ghostty surface"))
        self.assertEqual(self.cwd("0xaaa", mapping)[0], f"{HOME}/personal/github/pc-tenant")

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
