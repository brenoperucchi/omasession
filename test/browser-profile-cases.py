"""Behavioral contracts for restoring every browser profile and app window."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import replay  # noqa: E402
import resolve  # noqa: E402


class AppWindowCases(unittest.TestCase):
    def test_app_window_class_rebuilds_profile_and_url(self) -> None:
        self.assertEqual(resolve.app_window_argv("brave-x.com__-Profile_4", {}),
                         ["brave", "--profile-directory=Profile 4", "--app=https://x.com/"])

    def test_path_comes_back_from_underscores(self) -> None:
        self.assertEqual(resolve.app_window_argv("chromium-github.com__dmkenney_omasession-Default", {}),
                         ["chromium", "--profile-directory=Default",
                          "--app=https://github.com/dmkenney/omasession"])

    def test_desktop_entry_url_wins_when_it_encodes_to_the_class(self) -> None:
        index = {"hey": {"Exec": "omarchy-launch-webapp https://app.hey.com/imbox?x=1"}}
        self.assertEqual(resolve.app_window_argv("brave-app.hey.com__imbox-Default", index)[-1],
                         "--app=https://app.hey.com/imbox?x=1")

    def test_ordinary_browser_window_is_not_an_app(self) -> None:
        self.assertIsNone(resolve.app_window_argv("brave-browser", {}))
        self.assertIsNone(resolve.app_window_argv("com.mitchellh.ghostty", {}))

    def test_chrome_and_chromium_app_windows_are_recognised(self) -> None:
        # Both browsers name app windows "chrome-<host>_<path>-<profile>".
        klass = "chrome-x.com__-Profile_2"
        self.assertEqual(resolve.app_window_argv(klass, {}),
                         ["chromium", "--profile-directory=Profile 2", "--app=https://x.com/"])
        self.assertEqual(resolve.app_window_label(klass, {}), "x.com")

    def test_the_window_process_names_the_browser(self) -> None:
        for comm, binary in (("chrome", "google-chrome-stable"), ("chromium", "chromium"),
                             ("brave", "brave"), ("helium", "helium-browser")):
            with patch.object(resolve.Path, "read_text", return_value=f"{comm}\n"):
                argv = resolve.app_window_argv("chrome-x.com__-Default", {}, pid=1234)
            self.assertEqual(argv[0], binary, comm)

    def test_an_unknown_process_falls_back_to_the_class(self) -> None:
        with patch.object(resolve.Path, "read_text", side_effect=OSError):
            self.assertEqual(resolve.app_window_argv("brave-x.com__-Default", {}, pid=1234)[0],
                             "brave")
        with patch.object(resolve.Path, "read_text", return_value="python3\n"):
            self.assertEqual(resolve.app_window_argv("brave-x.com__-Default", {}, pid=1234)[0],
                             "brave")

    def test_resolve_uses_the_app_rebuild_before_the_shared_command_line(self) -> None:
        result = resolve.resolve({"class": "brave-x.com__-Profile_4", "pid": 1}, {})
        self.assertEqual(result["via"], "app window")
        self.assertIn("--app=https://x.com/", result["argv"])


class ProfileCases(unittest.TestCase):
    def test_browser_command_names_the_profile_once(self) -> None:
        cmd = replay.browser_command("brave --profile-directory=Default", profile="Profile 3")
        self.assertIn("'--profile-directory=Profile 3'", cmd)
        self.assertNotIn("--profile-directory=Default", cmd)
        self.assertIn("--restore-last-session", cmd)

    def test_last_active_profiles_reads_local_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Local State").write_text(json.dumps(
                {"profile": {"last_active_profiles": ["Default", "Profile 3", "../evil", 7]}}))
            with patch.object(replay, "profile_root", return_value=root):
                self.assertEqual(replay.last_active_profiles("brave-browser"),
                                 ["Default", "Profile 3"])

    def test_missing_local_state_means_unknown(self) -> None:
        with patch.object(replay, "profile_root", return_value=Path("/nonexistent")):
            self.assertEqual(replay.last_active_profiles("brave-browser"), [])

    def test_arming_writes_the_named_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefs = root / "Profile 3" / "Preferences"
            prefs.parent.mkdir()
            prefs.write_text(json.dumps({"profile": {"exit_type": "Crashed"}}))
            with patch.object(replay, "profile_root", return_value=root), \
                    patch.object(replay, "profile_in_use", return_value=False), \
                    patch.object(replay, "browser_major_version", return_value=None):
                self.assertTrue(replay.arm_browser_profile("brave-browser", "Profile 3"))
            self.assertEqual(json.loads(prefs.read_text())["profile"]["exit_type"], "Normal")


    def linked_profile(self, tmp: str, link: str) -> tuple[Path, Path]:
        """A browser dir where one part of "Profile 1" links into another profile."""
        root = Path(tmp) / "Helium"
        other = root / "Profile 2"
        (other / "Sessions").mkdir(parents=True)
        (other / "Preferences").write_text(json.dumps({"profile": {"exit_type": "Crashed"}}))
        chosen = root / "Profile 1"
        if not link:
            chosen.symlink_to(other)
        else:
            chosen.mkdir()
            (chosen / "Sessions").mkdir()
            (chosen / "Preferences").write_text("{}")
            if link == "Sessions":
                (chosen / link).rmdir()
            else:
                (chosen / link).unlink()
            (chosen / link).symlink_to(other / link)
        return root, other

    def test_a_linked_profile_or_preferences_is_never_armed(self) -> None:
        for link in ("", "Preferences"):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as tmp:
                root, other = self.linked_profile(tmp, link)
                before = (other / "Preferences").read_text()
                with patch.object(replay, "profile_root", return_value=root), \
                        patch.object(replay, "profile_in_use", return_value=False), \
                        patch.object(replay, "browser_major_version", return_value=None):
                    self.assertFalse(replay.arm_browser_profile("helium", "Profile 1"))
                self.assertEqual((other / "Preferences").read_text(), before)

    def test_repair_never_reaches_sessions_through_a_link(self) -> None:
        for link in ("", "Sessions"):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as tmp:
                root, _other = self.linked_profile(tmp, link)
                with patch.object(replay, "profile_root", return_value=root), \
                        patch.object(replay, "profile_in_use", return_value=False), \
                        patch.object(replay, "repair_sessions") as repair, \
                        patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                    replay.repair_browser_session("helium", 2, ["Profile 1"])
                repair.assert_not_called()

    def test_a_swapped_temp_file_never_becomes_preferences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Chromium"
            prefs = root / "Default" / "Preferences"
            prefs.parent.mkdir(parents=True)
            prefs.write_text("{}")
            outside = Path(tmp) / "outside"
            outside.write_text("other")
            real_fsync = os.fsync

            def swap(fd):
                real_fsync(fd)
                for temp in prefs.parent.glob(".omasession-*"):
                    temp.unlink()
                    temp.symlink_to(outside)

            with patch.object(replay, "profile_root", return_value=root), \
                    patch.object(replay, "profile_in_use", return_value=False), \
                    patch.object(replay, "browser_major_version", return_value=None), \
                    patch.object(replay.os, "fsync", side_effect=swap):
                self.assertFalse(replay.arm_browser_profile("chromium", "Default"))
            self.assertFalse(prefs.is_symlink())
            self.assertEqual(prefs.read_text(), "{}")
            self.assertEqual(outside.read_text(), "other")
            self.assertEqual([p.name for p in prefs.parent.iterdir()], ["Preferences"])

    def test_a_linked_profile_is_not_read_for_the_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, _other = self.linked_profile(tmp, "Preferences")
            self.assertTrue(replay.linked_profile(root / "Profile 1"))
            (root / "Default").mkdir()
            spec = {"launch_cmd": "chromium", "browser_profiles": "Profile 1,Default",
                    "workspace": 1}
            with patch.object(replay, "profile_root", return_value=root), \
                    patch.object(replay, "mapped", return_value=[]), \
                    patch.object(replay.restore_log, "profile_lines", return_value=[]) as lines, \
                    patch.object(replay, "arm_browser_profile", side_effect=RuntimeError("stop")):
                with self.assertRaises(RuntimeError):
                    replay.restore_browser("chromium", [spec], [], set())
            self.assertEqual([c.args[0].parent.name for c in lines.call_args_list], ["Default"])

    def test_a_linked_sibling_does_not_shrink_the_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Chromium"
            (root / "Default" / "Sessions").mkdir(parents=True)
            (root / "Profile 1").mkdir()
            (root / "Profile 1" / "Sessions").symlink_to(root / "Default" / "Sessions")
            with patch.object(replay, "profile_root", return_value=root), \
                    patch.object(replay, "profile_in_use", return_value=False), \
                    patch.object(replay, "session_window_count", return_value=1), \
                    patch.object(replay, "repair_sessions", return_value="ok") as repair, \
                    patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                replay.repair_browser_session("chromium", 4, ["Default", "Profile 1"])
            self.assertEqual([c.args[2] for c in repair.call_args_list], [4])

    def test_a_held_directory_refuses_links_and_survives_a_swap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chosen, other = Path(tmp) / "chosen", Path(tmp) / "other"
            chosen.mkdir()
            other.mkdir()
            (Path(tmp) / "link").symlink_to(other)
            with self.assertRaises(OSError), replay.pinned_dir(Path(tmp) / "link"):
                pass
            with replay.pinned_dir(chosen) as held:
                chosen.rename(Path(tmp) / "moved")
                chosen.symlink_to(other)
                (held / "Preferences").write_text("{}")
            self.assertEqual(list(other.iterdir()), [])

    def test_repair_still_runs_under_a_linked_browser_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "disk"
            (real / "Default" / "Sessions").mkdir(parents=True)
            root = Path(tmp) / "Helium"
            root.symlink_to(real, target_is_directory=True)
            with patch.object(replay, "profile_root", return_value=root), \
                    patch.object(replay, "profile_in_use", return_value=False), \
                    patch.object(replay, "repair_sessions", return_value="ok") as repair, \
                    patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                replay.repair_browser_session("helium", 2, ["Default"])
            repair.assert_called_once()

    def test_a_profile_name_that_is_a_path_is_never_armed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Brave"
            root.mkdir()
            outside = Path(tmp) / "Preferences"
            outside.write_text("{}")
            with patch.object(replay, "profile_root", return_value=root), \
                    patch.object(replay, "profile_in_use", return_value=False):
                for name in ("..", ".", "", "/etc", "a/b"):
                    self.assertFalse(replay.arm_browser_profile("brave-browser", name), name)
            self.assertEqual(outside.read_text(), "{}")


class ProfileInUseCases(unittest.TestCase):
    """profile_in_use against real processes, under a name no browser has."""

    COMM = f"omas-{os.getpid()}"  # so two runs never see each other

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "Helium"
        self.make_profile(self.root)
        self.prefs = self.root / "Default" / "Preferences"
        self.binary = self.tmp / self.COMM
        shutil.copy(shutil.which("bash"), self.binary)

    def make_profile(self, root: Path) -> None:
        (root / "Default" / "Sessions").mkdir(parents=True)
        (root / "Default" / "Preferences").write_text("{}")

    def start(self, *flags: str, title: str = "") -> None:
        proc = subprocess.Popen([title or str(self.binary), "-c", "read _", *flags],
                                executable=self.binary, cwd=self.tmp, stdin=subprocess.PIPE)
        self.addCleanup(proc.communicate)
        # Popen returns a moment before the kernel publishes the new name.
        entry = Path(f"/proc/{proc.pid}")
        deadline = time.monotonic() + 5
        while (entry.joinpath("comm").read_text().strip() != self.COMM
               or not entry.joinpath("cmdline").read_bytes()):
            self.assertLess(time.monotonic(), deadline, "the stand-in did not start")
            time.sleep(0.001)

    def in_use(self) -> bool:
        return replay.profile_in_use(self.prefs, self.COMM)

    def test_no_browser_means_free(self) -> None:
        self.assertFalse(self.in_use())

    def test_the_same_path_is_in_use(self) -> None:
        self.start(f"--user-data-dir={self.root}")
        self.assertTrue(self.in_use())

    def test_a_linked_path_to_the_browser_directory_is_in_use(self) -> None:
        (self.tmp / "alias").symlink_to(self.root)
        self.start(f"--user-data-dir={self.tmp / 'alias'}")
        self.assertTrue(self.in_use())

    def test_a_path_with_dots_is_in_use(self) -> None:
        self.start(f"--user-data-dir={self.tmp}/Helium/../Helium/")
        self.assertTrue(self.in_use())

    def test_another_directory_that_links_to_the_profile_is_in_use(self) -> None:
        for part in ("", "Preferences", "Sessions"):
            with self.subTest(part=part):
                other = self.tmp / f"other{part}"
                self.make_profile(other)
                link = other / "Default" / part
                if part == "Preferences":
                    link.unlink()
                else:
                    shutil.rmtree(link)
                link.symlink_to(self.root / "Default" / part)
                args = [b"helium", b"--user-data-dir=" + os.fsencode(other)]
                self.assertTrue(replay.browser_shares_profile(
                    args, replay.profile_ids(self.root / "Default")))

    def test_a_separate_directory_is_not_in_use(self) -> None:
        # Its name starts with ours, which the old text match took for ours.
        other = self.tmp / "Helium-beta"
        self.make_profile(other)
        self.start(f"--user-data-dir={other}")
        self.start(title=f"/opt/helium/helium --type=renderer --user-data-dir={other}")
        self.assertFalse(self.in_use())

    def test_an_unknown_data_directory_counts_as_in_use(self) -> None:
        other = self.tmp / "Other"
        self.make_profile(other)
        ours = replay.profile_ids(self.root / "Default")
        for flags in ([], ["--user-data-dir"], ["--user-data-dir="], ["--user-data-dir=Other"],
                      ["--", f"--user-data-dir={other}"],
                      [f"--user-data-dir={other}", f"--user-data-dir={self.root}"]):
            with self.subTest(flags=flags):
                self.assertTrue(replay.browser_shares_profile(
                    [b"helium", *map(os.fsencode, flags)], ours))

    def test_a_directory_that_cannot_be_read_counts_as_in_use(self) -> None:
        self.start(f"--user-data-dir={self.tmp / 'gone'}")
        self.assertTrue(self.in_use())

    def test_a_process_that_cannot_be_read_counts_as_in_use(self) -> None:
        self.start(f"--user-data-dir={self.tmp / 'gone'}")
        with patch.object(replay.Path, "read_bytes", side_effect=PermissionError):
            self.assertTrue(self.in_use())

    def test_nothing_is_rewritten_while_a_linked_path_is_open(self) -> None:
        (self.tmp / "alias").symlink_to(self.root)
        self.start(f"--user-data-dir={self.tmp / 'alias'}")
        spec = {**replay.BROWSERS["helium"], "comm": self.COMM}
        with patch.object(replay, "profile_root", return_value=self.root), \
                patch.dict(replay.BROWSERS, {"helium": spec}), \
                patch.object(replay, "browser_major_version", return_value=None), \
                patch.object(replay, "repair_sessions") as repair, \
                patch.dict(os.environ, {"XDG_STATE_HOME": str(self.tmp)}):
            self.assertFalse(replay.arm_browser_profile("helium"))
            replay.repair_browser_session("helium", 2)
        repair.assert_not_called()
        self.assertEqual(self.prefs.read_text(), "{}")

    def test_the_version_is_asked_before_the_check(self) -> None:
        order = []
        with patch.object(replay, "profile_root", return_value=self.root), \
                patch.object(replay, "browser_major_version",
                             side_effect=lambda _b: order.append("version")), \
                patch.object(replay, "profile_in_use",
                             side_effect=lambda *_: order.append("check") or False):
            self.assertTrue(replay.arm_browser_profile("helium"))
        self.assertEqual(order, ["version", "check"])


class ColdLaunchCases(unittest.TestCase):
    """How restore_browser launches a stopped browser, one profile or several."""

    def launch(self, profiles: str):
        spec = [{"app_id": "chromium", "launch_cmd": "chromium", "workspace": "1",
                 "browser_profiles": profiles}]
        with patch.object(replay, "mapped", return_value=[]), \
                patch.object(replay, "arm_browser_profile", return_value=True), \
                patch.object(replay, "repair_browser_session") as repair, \
                patch.object(replay, "find_new", return_value=None) as find_new, \
                patch.object(replay, "wait_for_browser", return_value=[]), \
                patch.object(replay, "dispatch") as dispatch, \
                patch.object(replay.time, "sleep") as sleep, \
                patch("sys.stdout"):
            replay.restore_browser("chromium", spec, [], set())
        launches = [c.args[1] for c in dispatch.call_args_list if c.args[0] == "exec_cmd"]
        return repair, find_new, sleep, launches

    def test_one_profile_launches_without_waiting(self) -> None:
        repair, find_new, sleep, launches = self.launch("Default")
        self.assertEqual(len(launches), 1)
        find_new.assert_not_called()
        sleep.assert_not_called()
        repair.assert_called_once_with("chromium", 1, ["Default"])

    def test_more_profiles_wait_once_for_the_browser_then_hand_over(self) -> None:
        repair, find_new, sleep, launches = self.launch("Default,Profile 1,Profile 2")
        self.assertEqual(len(launches), 3)
        self.assertIn("--profile-directory=Profile 2", launches[2])
        self.assertEqual(find_new.call_count, 1)
        sleep.assert_not_called()
        repair.assert_called_once_with("chromium", 1, ["Default", "Profile 1", "Profile 2"])


if __name__ == "__main__":
    unittest.main()
