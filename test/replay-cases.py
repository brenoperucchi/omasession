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
        self.sessions.mkdir()
        (root / "chrome" / "Profile 1" / "Sessions").mkdir(parents=True)
        self.backups = root / "state" / "omasession" / "browser-sessions" / "google-chrome"

    def tearDown(self) -> None:
        self.env.stop()
        self.browsers.stop()
        self.tmp.cleanup()

    def run_repair(self, app: str = "google-chrome", running: bool = False):
        out = io.StringIO()
        self.repaired = []

        def fake(sessions, backups, room):
            self.repaired.append((Path(os.path.realpath(sessions)), backups, room))
            return "ok"

        with patch.object(replay, "profile_in_use", return_value=running), \
             patch.object(replay, "repair_sessions", side_effect=fake) as repair, \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session(app, 4)
        return repair, out.getvalue()

    def test_repairs_the_profile_sessions_into_the_state_backups(self) -> None:
        repair, out = self.run_repair()

        self.assertEqual(self.repaired, [(self.sessions.resolve(), self.backups, 4)])
        self.assertIn("google-chrome session: ok", out)

    def test_every_profile_is_repaired_within_the_saved_window_count(self) -> None:
        # Profile 1 already has 1 window open in its session; the save had 4 in
        # all, so Default may only grow to 3, and Profile 1 to what Default left.
        counts = {"Default": 1, "Profile 1": 1}

        def name(sessions):
            return Path(os.path.realpath(sessions)).parent.name

        def count(sessions):
            # The first count reads by path, the later one the held directory.
            return counts[name(sessions)]

        seen = []

        def repair(sessions, backups, room):
            seen.append((name(sessions), backups, room))
            counts[name(sessions)] = min(room, 3)
            return "ok"

        out = io.StringIO()
        with patch.object(replay, "profile_in_use", return_value=False), \
             patch.object(replay, "session_window_count", side_effect=count), \
             patch.object(replay, "repair_sessions", side_effect=repair), \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session("google-chrome", 4, ["Default", "Profile 1"])

        self.assertEqual(seen, [
            ("Default", self.backups, 3),
            ("Profile 1", self.backups / "Profile 1", 1),
        ])
        self.assertIn("google-chrome Default session: ok", out.getvalue())
        self.assertIn("google-chrome Profile 1 session: ok", out.getvalue())

    def test_a_running_profile_does_not_stop_the_others(self) -> None:
        out = io.StringIO()
        repaired = []
        with patch.object(replay, "profile_in_use",
                          side_effect=lambda prefs, _comm: prefs.parent.name == "Default"), \
             patch.object(replay, "repair_sessions",
                          side_effect=lambda s, *_: repaired.append(os.path.realpath(s)) or "ok"), \
             contextlib.redirect_stdout(out):
            replay.repair_browser_session("google-chrome", 4, ["Default", "Profile 1"])

        self.assertEqual([Path(p).parent.name for p in repaired], ["Profile 1"])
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


class HeliumCases(unittest.TestCase):
    """Helium is Chromium underneath, with its own class, suffix and version."""

    def test_helium_is_restored_as_a_browser(self) -> None:
        self.assertIn("helium", replay.BROWSERS)
        self.assertEqual(replay.profile_root("helium"),
                         Path("~/.config/net.imput.helium").expanduser())

    def test_helium_suffix_is_stripped(self) -> None:
        self.assertEqual(replay.strip_suffix("Gatus - Helium"), "Gatus")
        self.assertTrue(replay.is_blank_tab("New Tab - Helium"))

    def test_version_reads_the_chromium_milestone(self) -> None:
        for out, major in (("Helium 0.22.7.1 (Chromium 158.0.8127.107)\n", 158),
                           ("Chromium 158.0.8127.107 Arch Linux\n", 158),
                           ("Google Chrome 147.0.7727.55\n", 147)):
            result = type("Done", (), {"stdout": out})()
            with patch.object(replay.subprocess, "run", return_value=result):
                self.assertEqual(replay.browser_major_version("x"), major, out)

    def test_custom_data_directory_never_arms_the_default_profile(self) -> None:
        cases = (
            ("helium-browser --user-data-dir=/custom", {}, False),
            ("helium-browser --user-data-dir /custom", {}, False),
            ("helium-browser --profile-directory=Work", {}, False),
            ("helium-browser", {"BASH_ENV": "/custom/startup"}, False),
            ("helium-browser -user-data-dir=/custom", {}, False),
            ("env CHROME_USER_DATA_DIR=/custom helium-browser", {}, False),
            ("helium-browser", {"CHROME_USER_DATA_DIR": "/custom"}, False),
            ("helium-browser", {"XDG_CONFIG_HOME": "/custom"}, False),
            ("helium-browser", {"HELIUM_USER_FLAGS": "--user-data-dir=/custom"}, False),
            ("helium-browser", {}, True),
            ("/custom/helium-wrapper", {}, False),
        )
        for command, env, user_flags in cases:
            with self.subTest(command=command, env=env, user_flags=user_flags):
                self.check_launch(command, env, user_flags=user_flags, profile_available=True,
                                  should_arm=False)

    def test_flags_without_a_data_directory_keep_session_repair(self) -> None:
        extensions = "--load-extension=/usr/share/omarchy/default/chromium/extensions/copy-url\n"
        cases = (
            # Omarchy's flags file only loads extensions.
            ({"flags_text": extensions}, {}, True),
            ({"flags_text": "# --user-data-dir=/custom\n\n" + extensions}, {}, True),
            ({"flags_text": extensions + "--user-data-dir /custom\n"}, {}, False),
            ({"flags_text": "--ozone-platform=wayland --user-data-dir=/custom\n"}, {}, False),
            ({"flags_text": "--load-extension=/theme#1 --user-data-dir=/custom\n"}, {}, False),
            ({"flags_text": "--load-extension=/theme#1\n"}, {}, True),
            ({"flags_text": "--load-extension=$HELIUM_EXTENSION\n"}, {}, False),
            ({"flags_text": "--unbalanced 'quote\n"}, {}, False),
            ({"system_flags_text": extensions}, {}, True),
            ({"system_flags_text": "--user-data-dir=/custom\n"}, {}, False),
            ({"system_flags_text": "--profile-directory=Work\n"}, {}, False),
            ({}, {"HELIUM_USER_FLAGS": "--ozone-platform=wayland"}, True),
            # helium-browser-bin's own launcher.
            ({"launcher": "/opt/helium-browser-bin/helium-wrapper"}, {}, True),
        )
        for files, env, should_repair in cases:
            with self.subTest(files=files, env=env):
                self.check_launch("helium-browser", env, user_flags=False, profile_available=True,
                                  should_arm=should_repair, **files)

    def test_uncertain_flags_file_blocks_profile_repair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "helium-browser-flags.conf"
            self.assertFalse(replay.helium_flags_may_select_profile(path))
            path.write_bytes(b"\xff")
            self.assertTrue(replay.helium_flags_may_select_profile(path))
            path.write_text("#" * (64 * 1024 + 1))
            self.assertTrue(replay.helium_flags_may_select_profile(path))
            path.unlink()
            path.symlink_to(Path(directory) / "absent")
            self.assertTrue(replay.helium_flags_may_select_profile(path))
            path.unlink()
            os.mkfifo(path)
            self.assertTrue(replay.helium_flags_may_select_profile(path))

    def test_profile_repair_requires_the_compositor_environment(self) -> None:
        for env in (None, {"HOME": "/custom"}):
            with self.subTest(env=env), \
                 patch.object(replay, "helium_launch_environment", return_value=env):
                self.assertFalse(replay.helium_uses_default_profile("helium-browser"))

    def test_missing_profile_gets_one_native_launch(self) -> None:
        self.check_launch("helium-browser", {}, user_flags=False, profile_available=False,
                          should_arm=True)

    def test_standard_profile_keeps_session_repair(self) -> None:
        self.check_launch("helium-browser", {}, user_flags=False, profile_available=True,
                          should_arm=True)

    def check_launch(self, command, env, *, user_flags, profile_available, should_arm,
                     flags_text=None, system_flags_text=None,
                     launcher="/opt/helium/helium-wrapper"):
        specs = [{"launch_cmd": command, "workspace": str(i), "title": f"Tab {i}"}
                 for i in (1, 2)]
        titles = [dict(spec, **{"class": "helium"}) for spec in specs]
        # Return only one window. In the native-only case, no extra launch
        # should try to fill the missing slot with a new blank window.
        windows = [{"address": "0x1", "title": "Tab 1 - Helium"}]
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            if user_flags:
                flags_text = "--user-data-dir=/custom\n"
            if flags_text is not None:
                flags = home / ".config" / "helium-browser-flags.conf"
                flags.parent.mkdir()
                flags.write_text(flags_text)
            if system_flags_text is not None:
                (home / "system-flags.conf").write_text(system_flags_text)
            with (
                patch.dict(os.environ, env, clear=True),
                patch("pathlib.Path.home", return_value=home),
                patch.object(replay, "helium_launch_environment",
                             return_value={"HOME": str(home), **env}),
                patch("shutil.which", side_effect=lambda name, **kwargs: {
                    "helium-browser": launcher,
                    "env": "/usr/bin/env",
                }.get(name)),
                patch.object(replay, "HELIUM_SYSTEM_FLAGS", home / "system-flags.conf"),
                patch.object(replay, "mapped", return_value=[]),
                patch.object(replay, "last_active_profiles", return_value=["Default"]),
                patch.object(replay.restore_log, "profile_lines", return_value=[]),
                patch.object(replay, "arm_browser_profile", return_value=profile_available) as arm,
                patch.object(replay, "repair_browser_session") as repair,
                patch.object(replay, "find_new", return_value=None),
                patch.object(replay, "wait_for_browser", return_value=windows),
                patch.object(replay, "dispatch") as dispatch,
                patch.object(replay, "place_browser"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                placed = replay.restore_browser("helium", specs, titles, set())
        self.assertEqual(placed, 1)
        self.assertEqual(arm.called, should_arm)
        self.assertEqual(repair.called, should_arm and profile_available)
        if should_arm and profile_available:
            self.assertEqual(dispatch.call_count, 2)
        else:
            dispatch.assert_called_once()
        self.assertIn("--restore-last-session", dispatch.call_args_list[0].args[1])


if __name__ == "__main__":
    unittest.main()
