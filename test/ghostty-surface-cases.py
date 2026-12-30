#!/usr/bin/env python3
"""Ghostty's surface lookups, manual and automatic, and the per-save directory."""

from __future__ import annotations

import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import ghostty_surfaces as G  # noqa: E402
import resolve  # noqa: E402

HOME = str(Path.home())
SHELL_AGE = G.shell_age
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


class AutoCases(unittest.TestCase):
    """ghosttyAutoFolders: every save may run it, so it must never select a
    tab or move focus, and prefers no directory to a wrong one."""

    THREE = {"0xa1": "0xaaa", "0xb2": "0xbbb", "0xc3": "0xccc"}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "state"
        self.active = "0xaaa"
        self.option = True
        self.option_calls: list[bool] = []
        self.age: float | None = 60.0
        self.asked: list[str] = []
        self.enterContext(patch.object(G, "bus_owner", return_value=(":1.7", 10)))
        self.enterContext(patch.object(G, "live_surfaces", side_effect=lambda _: {
            sid: sid for sid in self.shells}))
        self.enterContext(patch.object(G, "shell_age", side_effect=lambda pid: (
            self.age if pid in self.new else 60.0)))
        self.enterContext(patch.object(G, "event_socket", side_effect=self.connect))
        self.enterContext(patch.object(G, "active_window", side_effect=lambda: self.active))
        self.enterContext(patch.object(G, "focus_on_activate", side_effect=lambda: self.option))
        self.enterContext(patch.object(G, "set_focus_on_activate", side_effect=self.set_option))
        self.focus = self.enterContext(patch.object(G, "focus_window"))
        self.present = self.enterContext(patch.object(G, "present", side_effect=self.answer))
        self.enterContext(patch.object(G, "ANSWER_TIMEOUT", 0.025))

    def connect(self):
        ours, self.theirs = socket.socketpair()
        self.addCleanup(self.theirs.close)
        return ours

    def set_option(self, value: bool) -> bool:
        self.option_calls.append(value)
        self.option = value
        return True

    def answer(self, _name, sid):
        """Hyprland with the option off: urgent, except for the focused window."""
        self.assertFalse(self.option)
        self.asked.append(sid)
        address = self.shells[sid]
        if address and address != self.active:
            self.theirs.sendall(f"urgent>>{address[2:]}\n".encode())
        return True

    def save(self, shells: dict[str, str | None], windows: set[str] | None = None,
             new: set[str] = frozenset()) -> dict[str, str]:
        """One save of this desktop. shells: {surface ID: the window it is in}."""
        self.shells, self.new, self.asked, self.option_calls = shells, new, [], []
        windows = windows or {address for address in shells.values() if address}
        got = G.auto_surfaces([client(address) for address in sorted(windows)], str(self.state))
        self.focus.assert_not_called()
        self.assertTrue(self.option)
        self.assertTrue(all(len(sids) == 1 for sids in got.values()))
        return {sids[0]: address for address, sids in got.items()}

    def cache(self) -> dict:
        return json.loads((self.state / G.CACHE_NAME).read_text())

    def test_every_window_gets_its_shell_and_the_next_save_asks_nothing(self):
        self.assertEqual(self.save(self.THREE), self.THREE)
        self.assertEqual(self.option_calls, [False, True])
        self.assertEqual(self.asked, ["0xa1", "0xb2", "0xc3", "0xa1"])
        self.assertEqual(self.save(self.THREE), self.THREE)
        self.assertEqual((self.asked, self.option_calls), ([], []))

    def test_an_option_that_is_already_off_is_left_alone(self):
        self.option = False
        self.shells, self.new = self.THREE, set()
        got = G.auto_surfaces([client(a) for a in self.THREE.values()], str(self.state))
        self.assertEqual(len(got), 3)
        self.assertEqual(self.option_calls, [])

    def test_one_window_needs_no_question(self):
        self.assertEqual(self.save({"0xa1": "0xaaa"}), {})
        self.assertEqual(self.save({"0xa1": "0xaaa", "0xb2": "0xaaa"}), {})
        self.assertEqual(self.asked, [])

    def test_a_closed_window_leaves_the_cache_without_a_question(self):
        self.save(self.THREE)
        two = {"0xa1": "0xaaa", "0xb2": "0xbbb"}
        self.assertEqual(self.save(two), two)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.cache(), {"windows": {"0xaaa": ["0xa1"], "0xbbb": ["0xb2"]}})

    def test_tabs_are_never_asked_about_and_clear_the_cache(self):
        self.save(self.THREE)
        for _ in range(2):
            self.assertEqual(self.save(dict(self.THREE, **{"0xd4": "0xbbb"})), {})
            self.assertEqual((self.asked, self.option_calls), ([], []))
        self.assertEqual(self.cache(), {"windows": {}})
        self.assertEqual(self.save(self.THREE), self.THREE)

    def test_a_tab_that_moved_between_windows_is_asked_about_again(self):
        # Same windows and surface IDs before and after; the save in between
        # saw the temporary tabs.
        self.save(self.THREE)
        self.save(dict(self.THREE, **{"0xd4": "0xaaa"}))
        swapped = {"0xa1": "0xbbb", "0xb2": "0xaaa", "0xc3": "0xccc"}
        self.assertEqual(self.save(swapped), swapped)

    def test_a_shell_dragged_out_between_two_saves_is_not_mistaken(self):
        # A new tab opened in 0xaaa, then its first shell dragged to a new
        # window. "One new shell, one new window" would pair them wrongly.
        self.save({"0xa1": "0xaaa", "0xb2": "0xbbb"})
        moved = {"0xd4": "0xaaa", "0xb2": "0xbbb", "0xa1": "0xddd"}
        self.assertEqual(self.save(moved), moved)
        self.assertEqual(set(self.asked), set(moved))

    def test_a_young_shell_waits_for_its_window(self):
        self.save(self.THREE)
        four = dict(self.THREE, **{"0xd4": "0xddd"})
        for self.age in (0.3, None):
            self.assertEqual(self.save(four, set(self.THREE.values()), {"0xd4"}), self.THREE)
            self.assertEqual(self.asked, [])
        self.age = 60.0
        self.assertEqual(self.save(four), four)

    def test_a_shell_without_a_window_is_not_given_the_focused_one(self):
        # The quick terminal's shell next to a window whose command exited:
        # the counts match, but two shells stay silent.
        self.assertEqual(self.save({"0xa1": "0xaaa", "0xb2": None}, {"0xaaa", "0xbbb"}), {})
        # Focus elsewhere leaves nothing to explain even one silent shell.
        self.active = "0xfff"
        self.assertEqual(self.save({"0xa1": "0xaaa", "0xb3": None}, {"0xaaa", "0xbbb"}), {})

    def test_two_shells_in_one_window_reject_every_answer(self):
        got = self.save({"0xa1": "0xaaa", "0xb2": "0xbbb", "0xc3": "0xbbb"}, set(self.THREE.values()))
        self.assertEqual(got, {})

    def test_a_silent_shell_must_stay_silent(self):
        def late(name, sid):
            if sid == "0xb2" and "0xb2" not in self.asked:
                self.asked.append(sid)
                return True
            return self.answer(name, sid)

        self.present.side_effect = late
        # 0xb2's first answer is lost, which leaves only the focused window.
        self.active = "0xbbb"
        self.assertEqual(self.save({"0xa1": "0xccc", "0xb2": "0xaaa", "0xc3": "0xaaa"},
                                   {"0xaaa", "0xbbb", "0xccc"}), {})
        self.assertEqual(self.asked.count("0xb2"), 2)

    def test_a_focus_change_during_the_questions_rejects_them(self):
        def switch(name, sid):
            answered = self.answer(name, sid)
            if sid == "0xc3":
                self.active = "0xfff"
            return answered

        self.active = "0xeee"
        self.present.side_effect = switch
        self.assertEqual(self.save(self.THREE), {})

    def test_a_window_rule_that_takes_focus_ends_the_lookup(self):
        def focus(name, sid):
            answered = self.answer(name, sid)
            self.active = self.shells[sid]
            return answered

        self.active = "0xeee"
        self.present.side_effect = focus
        self.assertEqual(self.save(self.THREE), {})
        self.assertEqual(self.asked, ["0xa1"])

    def test_failed_lookups_stop_until_the_desktop_changes(self):
        self.present.side_effect = None
        self.present.return_value = False
        for _ in range(G.MAX_TRIES + 2):
            self.assertEqual(self.save(self.THREE), {})
        self.assertEqual(self.present.call_count, G.MAX_TRIES)
        self.present.side_effect = self.answer
        four = dict(self.THREE, **{"0xd4": "0xddd"})
        self.assertEqual(self.save(four), four)

    def test_an_unreadable_option_means_no_question(self):
        with patch.object(G, "focus_on_activate", return_value=None):
            self.assertEqual(self.save(self.THREE), {})
        self.assertEqual((self.asked, self.option_calls), ([], []))

    def test_the_option_comes_back_after_a_signal(self):
        def interrupted(_name, _sid):
            signal.raise_signal(signal.SIGTERM)
            self.fail("SIGTERM did not interrupt the lookup")

        def set_option(value):
            if value:
                signal.raise_signal(signal.SIGTERM)  # a second one waits its turn
            return self.set_option(value)

        self.present.side_effect = interrupted
        handlers = {number: signal.signal(number, G._interrupt)
                    for number in (signal.SIGTERM, signal.SIGHUP)}
        try:
            with patch.object(G, "set_focus_on_activate", side_effect=set_option), \
                 self.assertRaises(SystemExit):
                self.save(self.THREE)
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
        self.assertEqual(self.option_calls, [False, True])

    def test_a_repeated_signal_does_not_skip_the_cleanup(self):
        real = signal.pthread_sigmask

        def mask(how, signals):
            if how == signal.SIG_BLOCK:
                signal.raise_signal(signal.SIGTERM)  # just before it is blocked
            return real(how, signals)

        self.present.side_effect = lambda *_: signal.raise_signal(signal.SIGTERM)
        handlers = {number: signal.signal(number, G._interrupt)
                    for number in (signal.SIGTERM, signal.SIGHUP)}
        try:
            with patch.object(G.signal, "pthread_sigmask", side_effect=mask), \
                 self.assertRaises(SystemExit):
                self.save(self.THREE)
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
        self.assertEqual(self.option_calls, [False, True])

    def test_a_damaged_cache_is_asked_about_again(self):
        self.state.mkdir()
        for text in ("garbage", "[]", '{"windows": []}', '{"windows": {"0xaaa": "0xa1"}}',
                     '{"windows": {"0xaaa": ["0xa1", "0xb2"]}, "tries": 3}'):
            (self.state / G.CACHE_NAME).write_text(text)
            self.assertEqual(self.save(self.THREE), self.THREE, text)
            self.assertTrue(self.asked, text)

    def test_windows_of_another_process_are_left_out(self):
        self.shells, self.new = self.THREE, set()
        self.assertEqual(G.auto_surfaces([client("0xaaa", pid=99)], str(self.state)), {})

    def test_shell_age(self):
        self.assertGreaterEqual(SHELL_AGE(os.getpid()), 0)
        self.assertIsNone(SHELL_AGE(2 ** 22 + 12345))


class SettingCases(unittest.TestCase):
    """Which lookup bin/omasession asks session-save.sh for."""

    def requested(self, setting: str | None, env: str | None, *args: str) -> str:
        with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
            home = Path(folder)
            plugin = home / "plugin"
            (plugin / "bin").mkdir(parents=True)
            (plugin / "lib").mkdir()
            for source in (ROOT / "lib").glob("*.py"):
                (plugin / "lib" / source.name).symlink_to(source)
            (plugin / "bin" / "omasession").write_bytes((ROOT / "bin" / "omasession").read_bytes())
            stub = plugin / "lib" / "session-save.sh"
            stub.write_text('#!/bin/bash\necho "lookup=$OMASESSION_GHOSTTY_SURFACES"\n')
            stub.chmod(0o755)
            (home / ".config" / "omarchy").mkdir(parents=True)
            (home / ".config" / "omarchy" / "shell.json").write_text(
                '{"version": 1, "plugins": [{"id": "brenoperucchi.omasession"}]}')
            if setting is not None:
                (home / ".config" / "omasession").mkdir()
                (home / ".config" / "omasession" / "config.json").write_text(
                    '{"ghosttyAutoFolders": %s}' % setting)
            environment = {"HOME": folder, "PATH": "/usr/bin:/bin"}
            if env is not None:
                environment["OMASESSION_GHOSTTY_SURFACES"] = env
            result = subprocess.run(["bash", str(plugin / "bin" / "omasession"), "save", *args],
                                    capture_output=True, text=True, env=environment, check=False)
            found = re.search(r"^lookup=(.*)$", result.stdout, re.MULTILINE)
            self.assertIsNotNone(found, result.stdout + result.stderr)
            return found.group(1)

    def test_off_by_default(self):
        for setting in (None, "false", '"yes"'):
            self.assertEqual(self.requested(setting, None), "false", setting)
            self.assertEqual(self.requested(setting, None, "--if-enabled"), "false", setting)

    def test_on_covers_the_timer_and_manual_saves(self):
        self.assertEqual(self.requested("true", None), "auto")
        self.assertEqual(self.requested("true", None, "--if-enabled"), "auto")

    def test_the_environment_decides_only_for_a_manual_save(self):
        self.assertEqual(self.requested("true", "all"), "all")
        self.assertEqual(self.requested("true", "false"), "false")
        self.assertEqual(self.requested(None, "all"), "all")
        self.assertEqual(self.requested(None, "all", "--if-enabled"), "false")
        self.assertEqual(self.requested("true", "all", "--if-enabled"), "auto")


class InputCases(unittest.TestCase):
    def test_auto_needs_a_state_directory_and_reports_a_refused_one(self):
        with redirect_stderr(io.StringIO()) as problem, redirect_stdout(io.StringIO()):
            self.assertEqual(G.main(["ghostty_surfaces.py", "auto"]), 2)
            with patch.object(sys, "stdin", io.StringIO("[]")), \
                 patch.object(G, "auto_surfaces", side_effect=G.safe_fs.Refused("refusing /x")):
                self.assertEqual(G.main(["ghostty_surfaces.py", "auto", "/x"]), 1)
        self.assertIn("refusing /x", problem.getvalue())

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
