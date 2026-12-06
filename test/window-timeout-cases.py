#!/usr/bin/env python3
"""windowTimeoutSec: the knob for slow apps, wired the way restoreOrder is.

omasession-12/-13/-14 report windows counted missing after the fixed 15s
wait; the setting lets a machine with slow-starting apps raise it.
"""
import os
import re
import sys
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


if __name__ == "__main__":
    unittest.main()
