#!/usr/bin/env python3
"""Check configuration, wait behavior, and diagnostics for windowTimeoutSec."""
import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import replay  # noqa: E402


class WindowTimeoutSettingCases(unittest.TestCase):
    def test_replay_reads_the_env_with_default_and_bounds(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(replay._window_timeout(), 15.0)
        with patch.dict(os.environ, {"OMASESSION_WINDOW_TIMEOUT": "40"}):
            self.assertEqual(replay._window_timeout(), 40.0)
        # A typo or an absurd value must not break or hang the restore.
        for bad in ("", "abc", "3", "300"):
            with patch.dict(os.environ, {"OMASESSION_WINDOW_TIMEOUT": bad}):
                self.assertEqual(replay._window_timeout(), 15.0, bad)

    def test_cli_passes_the_setting_to_both_restore_paths(self) -> None:
        source = (ROOT / "bin" / "omasession").read_text(encoding="utf-8")
        self.assertIn("DEFAULT_WINDOW_TIMEOUT=15", source)
        for name in ("cmd_restore", "cmd_restore_app"):
            body = re.search(rf"^{name}\(\) \{{(?P<body>.*?)^\}}\n", source,
                             re.DOTALL | re.MULTILINE).group("body")
            self.assertIn('config_get windowTimeoutSec "$DEFAULT_WINDOW_TIMEOUT"', body, name)
            self.assertIn('OMASESSION_WINDOW_TIMEOUT="$window_timeout"', body, name)

    def test_restore_logs_the_effective_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / "last.toml"
            session.write_text('[session]\nname = "last"\n')
            for raw, expected in (("30.25", "30.25"), ("invalid", "15"), ("3", "15")):
                with self.subTest(raw=raw):
                    env = dict(os.environ, XDG_STATE_HOME=folder,
                               OMASESSION_RESTORE_TRIGGER="manual",
                               OMASESSION_WINDOW_TIMEOUT=raw)
                    result = subprocess.run(
                        [sys.executable, str(ROOT / "lib" / "replay.py"), str(session)],
                        capture_output=True, text=True, env=env, check=False,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("nothing to restore", result.stderr)
                    settings = next(line for line in result.stdout.splitlines()
                                    if line.startswith("settings: "))
                    self.assertIn(f"window_timeout={expected}", settings.split())

    def test_longer_wait_places_a_window_that_appears_after_20_seconds(self) -> None:
        window = {"address": "0x1", "class": "org.remmina.Remmina"}
        spec = {"app_id": window["class"], "launch_cmd": "remmina", "workspace": "1"}
        for timeout, expected in ((15, False), (30, True)):
            with self.subTest(timeout=timeout):
                elapsed = 0.0

                def sleep(delay: float) -> None:
                    nonlocal elapsed
                    elapsed += delay

                with (
                    patch.object(replay, "WINDOW_TIMEOUT", timeout),
                    patch.object(replay, "mapped", side_effect=lambda: [window] if elapsed >= 20 else []),
                    patch.object(replay.time, "monotonic", side_effect=lambda: elapsed),
                    patch.object(replay.time, "sleep", side_effect=sleep),
                    patch.object(replay, "dispatch"),
                    patch.object(replay, "place") as place,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(replay.restore(dict(spec), set(), 1, 1), expected)
                self.assertEqual(place.called, expected)


if __name__ == "__main__":
    unittest.main()
