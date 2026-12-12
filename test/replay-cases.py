#!/usr/bin/env python3
"""Behavioral contracts for browser title matching and session repair."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import replay  # noqa: E402


class ReplayCases(unittest.TestCase):
    def test_exact_title_is_reserved_before_approximate_match(self) -> None:
        windows = [
            {"title": "Report draft", "address": "0xa"},
            {"title": "Report", "address": "0xb"},
        ]
        candidates = [
            {"title": "Report", "workspace": "2"},
            {"title": "Report draft copy", "workspace": "3"},
        ]

        matches, remaining = replay.plan_browser_matches(windows, candidates)

        self.assertEqual(matches[1]["workspace"], "2")
        self.assertEqual(matches[0]["workspace"], "3")
        self.assertEqual(remaining, [])

    def test_a_window_on_the_staging_workspace_is_not_mapped(self) -> None:
        # Hyprland 0.57 leaves "id" out for a special workspace.
        staged = {"address": "0xa", "mapped": True,
                  "workspace": {"address": "special:omasession-restore",
                                "type": "special", "name": "special:omasession-restore"}}
        placed = {"address": "0xb", "mapped": True,
                  "workspace": {"address": "2", "id": 2, "type": "normal", "name": "2"}}

        with patch.object(replay, "clients", return_value=[staged, placed]):
            self.assertEqual(replay.mapped(), [placed])


class OmarchyTerminalRestoreCases(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.session = Path(temp_dir) / "last.toml"
        self.temporary_window = """
[[window]]
app_id = "org.omarchy.terminal"
workspace = "1"
launch_cmd = "foot --app-id=org.omarchy.terminal -- echo menu-command"
"""
        self.restore = self.enterContext(patch.object(replay, "restore", return_value=True))
        self.release_parked = self.enterContext(patch.object(replay, "release_parked", return_value=False))
        self.restore_tiled = self.enterContext(patch.object(replay, "restore_tiled"))
        self.restore_tiled.return_value.failed = False
        self.enterContext(patch.object(replay, "reserve_existing"))
        self.enterContext(patch.object(replay, "restore_order_enabled", return_value=False))
        self.enterContext(patch.object(replay, "mapped", return_value=[]))
        self.enterContext(patch.object(replay.restore_log, "context_lines", return_value=[]))

    def run_replay(self, *args: str) -> int:
        with patch.object(sys, "argv", ["replay.py", *args, str(self.session)]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return replay.main()

    def test_restores_normal_terminal_from_snapshot_with_menu_terminal(self) -> None:
        self.session.write_text(self.temporary_window + """
[[window]]
app_id = "foot"
workspace = "1"
launch_cmd = "foot"
""")
        self.assertEqual(self.run_replay(), 0)

        normal = {"app_id": "foot", "workspace": "1", "launch_cmd": "foot"}
        self.restore.assert_called_once_with(normal, set(), 1, 1, [])
        self.assertEqual(self.restore_tiled.call_args.args[0], [normal])

    def test_snapshot_with_only_menu_terminal_has_nothing_to_restore(self) -> None:
        self.session.write_text(self.temporary_window)
        self.assertEqual(self.run_replay(), 0)

        self.release_parked.assert_not_called()
        self.restore.assert_not_called()

    def test_app_filter_cannot_restore_a_menu_terminal(self) -> None:
        self.session.write_text(self.temporary_window)
        self.assertEqual(self.run_replay("--app", "org.omarchy.terminal"), 1)

        self.restore.assert_not_called()


class RepairBrowserSession(unittest.TestCase):
    """The session repair of docs/plans/008 never costs the rest of the restore."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        profile = root / "chrome" / "Default"
        profile.mkdir(parents=True)
        self.browsers = patch.dict(replay.BROWSERS, {"google-chrome": {
            **replay.BROWSERS["google-chrome"],
            "profile": str(profile / "Preferences")}})
        self.browsers.start()
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")})
        self.env.start()
        self.sessions = profile / "Sessions"
        self.backups = root / "state" / "omasession" / "browser-sessions" / "google-chrome"

    def tearDown(self) -> None:
        self.env.stop()
        self.browsers.stop()
        self.tmp.cleanup()

    def run_repair(self, app: str = "google-chrome", running: bool = False):
        out = io.StringIO()
        with patch.object(replay, "profile_in_use", return_value=running), \
             patch.object(replay, "repair_sessions", return_value="ok") as repair, \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session(app, 4)
        return repair, out.getvalue()

    def test_repairs_the_profile_sessions_into_the_state_backups(self) -> None:
        repair, out = self.run_repair()

        repair.assert_called_once_with(self.sessions, self.backups, 4)
        self.assertIn("google-chrome session: ok", out)

    def test_every_profile_is_repaired_within_the_saved_window_count(self) -> None:
        # Profile 1 already has 1 window open in its session; the save had 4 in
        # all, so Default may only grow to 3, and Profile 1 to what Default left.
        counts = {"Default": 1, "Profile 1": 1}
        root = self.sessions.parent.parent

        def count(sessions):
            return counts[sessions.parent.name]

        def repair(sessions, _backups, room):
            counts[sessions.parent.name] = min(room, 3)
            return "ok"

        out = io.StringIO()
        with patch.object(replay, "profile_in_use", return_value=False), \
             patch.object(replay, "session_window_count", side_effect=count), \
             patch.object(replay, "repair_sessions", side_effect=repair) as repair_mock, \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session("google-chrome", 4, ["Default", "Profile 1"])

        self.assertEqual([c.args for c in repair_mock.call_args_list], [
            (root / "Default" / "Sessions", self.backups, 3),
            (root / "Profile 1" / "Sessions", self.backups / "Profile 1", 1),
        ])
        self.assertIn("google-chrome Default session: ok", out.getvalue())
        self.assertIn("google-chrome Profile 1 session: ok", out.getvalue())

    def test_a_running_profile_does_not_stop_the_others(self) -> None:
        out = io.StringIO()
        with patch.object(replay, "profile_in_use",
                          side_effect=lambda prefs, _comm: prefs.parent.name == "Default"), \
             patch.object(replay, "repair_sessions", return_value="ok") as repair, \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session("google-chrome", 4, ["Default", "Profile 1"])

        self.assertEqual(repair.call_count, 1)
        self.assertEqual(repair.call_args.args[0].parent.name, "Profile 1")
        self.assertIn("Default session: left as is: the browser is running", out.getvalue())

    def test_unmeasured_browsers_are_not_touched(self) -> None:
        repair, out = self.run_repair("brave")

        repair.assert_not_called()
        self.assertEqual(out, "")

    def test_a_running_browser_is_left_alone(self) -> None:
        repair, out = self.run_repair(running=True)

        repair.assert_not_called()
        self.assertIn("the browser is running", out)

    def test_any_error_becomes_a_log_line(self) -> None:
        out = io.StringIO()
        with patch.object(replay, "profile_in_use", return_value=False), \
             patch.object(replay, "repair_sessions", side_effect=ValueError("boom")), \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session("google-chrome", 4)

        self.assertIn("left as is: ValueError: boom", out.getvalue())


if __name__ == "__main__":
    unittest.main()
