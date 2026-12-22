#!/usr/bin/env python3
"""App registry, exclusion rules, config validation and status --json."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import apps  # noqa: E402
import replay  # noqa: E402
import restore_log  # noqa: E402

BIN = ROOT / "bin" / "omasession"


class Registry(unittest.TestCase):
    def test_browser_ids_match_replay_browsers(self) -> None:
        browsers = {a.id for a in apps.APPS if a.kind == "browser"}
        self.assertEqual(browsers, set(replay.BROWSERS))

    def test_ids_unique_and_kinds_valid(self) -> None:
        self.assertEqual(len(apps.IDS), len(set(apps.IDS)))
        self.assertTrue(all(a.kind in {"browser", "terminal", "editor"} for a in apps.APPS))
        self.assertEqual(apps.IDS[0], "google-chrome")
        self.assertEqual(apps.IDS[-2:], ("ghostty", "zed"))

    def test_browser_class_matches_id(self) -> None:
        for a in apps.APPS:
            if a.kind == "browser":
                self.assertEqual(a.classes, {a.id})


class Exclusion(unittest.TestCase):
    def test_key_wins_even_when_empty(self) -> None:
        self.assertEqual(apps.excluded_from_config(
            {"restoreExcludedApps": "", "appRestoreGhostty": False}), [])

    def test_legacy_fallback(self) -> None:
        self.assertEqual(apps.excluded_from_config({"appRestoreGhostty": False}), ["ghostty"])
        self.assertEqual(apps.excluded_from_config({"appRestoreGhostty": True}), [])
        self.assertEqual(apps.excluded_from_config({}), [])

    def test_unknown_ids_ignored_and_deduped(self) -> None:
        self.assertEqual(apps.excluded_from_config(
            {"restoreExcludedApps": "zed, nope,ghostty,zed"}), ["ghostty", "zed"])

    def test_invalid_json_is_an_error_not_an_empty_list(self) -> None:
        r = subprocess.run([sys.executable, str(ROOT / "lib" / "apps.py"), "excluded"],
                           input='{"restoreExcludedApps":', capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")

    def test_parser_rejects_non_json_constants_and_invalid_utf8(self) -> None:
        cases = [b'{"restoreExcludedApps":NaN}', b'{"restoreExcludedApps":Infinity}',
                 b'{"restoreExcludedApps":-Infinity}', b'\xff\xfe{}',
                 b'{"restoreExcludedApp\x00":"google-chrome"}']
        for data in cases:
            r = subprocess.run([sys.executable, str(ROOT / "lib" / "apps.py"), "excluded"],
                               input=data, capture_output=True)
            self.assertEqual(r.returncode, 2, data)
            self.assertEqual(r.stdout, b"", data)
        ok = subprocess.run([sys.executable, str(ROOT / "lib" / "apps.py"), "excluded"],
                            input=b'{"restoreExcludedApps":"zed"}', capture_output=True)
        self.assertEqual(ok.stdout.strip(), b"zed")

    def test_hand_edited_array_is_accepted(self) -> None:
        self.assertEqual(apps.excluded_from_config(
            {"restoreExcludedApps": ["zed", "ghostty"]}), ["ghostty", "zed"])

    def test_wrong_type_counts_as_absent_and_keeps_legacy(self) -> None:
        for bad in (3, {"a": 1}, True, [1, 2]):
            self.assertEqual(apps.excluded_from_config(
                {"restoreExcludedApps": bad, "appRestoreGhostty": False}),
                ["ghostty"], bad)

    def test_validate(self) -> None:
        self.assertEqual(apps.validate_csv("zed,ghostty,zed"), "ghostty,zed")
        self.assertEqual(apps.validate_csv(""), "")
        with self.assertRaises(ValueError) as ctx:
            apps.validate_csv("zed,nope")
        self.assertIn("nope", str(ctx.exception))
        self.assertIn("google-chrome", str(ctx.exception))


def run_replay(windows: list[dict], env: dict) -> tuple[int, str]:
    body = '[session]\nname = "last"\n\n' + "".join(
        f'[[window]]\napp_id = "{w}"\nlaunch_cmd = "x"\nworkspace = "2"\n\n' for w in windows)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "last.toml"
        path.write_text(body, encoding="utf-8")
        out = io.StringIO()
        base = {k: v for k, v in os.environ.items()
                if not k.startswith("OMASESSION_")}
        with patch.object(sys, "argv", ["replay.py", str(path)]), \
             patch.dict(replay.os.environ, {**env}, clear=False), \
             patch.object(replay, "mapped", return_value=[]), \
             patch.object(replay, "release_parked", return_value=0), \
             contextlib.redirect_stdout(out):
            for k in ("OMASESSION_EXCLUDED_APPS", "OMASESSION_APP_RESTORE_GHOSTTY"):
                if k not in env:
                    replay.os.environ.pop(k, None)
            rc = replay.main()
        return rc, out.getvalue()


class ReplayFilter(unittest.TestCase):
    def test_all_excluded_message(self) -> None:
        rc, out = run_replay(["dev.zed.Zed", "ghostty"],
                             {"OMASESSION_EXCLUDED_APPS": "zed,ghostty"})
        self.assertEqual(rc, 0)
        self.assertIn("skipping 1 Zed window(s): excluded by restoreExcludedApps", out)
        self.assertIn("skipping 1 Ghostty window(s): excluded by restoreExcludedApps", out)
        self.assertIn("nothing to restore: all saved windows excluded by restoreExcludedApps", out)

    def test_browser_class_excluded(self) -> None:
        rc, out = run_replay(["google-chrome"], {"OMASESSION_EXCLUDED_APPS": "google-chrome"})
        self.assertEqual(rc, 0)
        self.assertIn("skipping 1 Chrome window(s)", out)

    def test_ghostty_alias_class(self) -> None:
        rc, out = run_replay(["com.mitchellh.ghostty", "ghostty"],
                             {"OMASESSION_EXCLUDED_APPS": "ghostty"})
        self.assertIn("skipping 2 Ghostty window(s)", out)

    def test_legacy_env_still_works(self) -> None:
        rc, out = run_replay(["ghostty"], {"OMASESSION_APP_RESTORE_GHOSTTY": "false"})
        self.assertEqual(rc, 0)
        self.assertIn("excluded by restoreExcludedApps", out)

    def test_new_env_wins_over_legacy(self) -> None:
        with patch.dict(replay.os.environ, {"OMASESSION_EXCLUDED_APPS": "",
                                            "OMASESSION_APP_RESTORE_GHOSTTY": "false"}):
            self.assertEqual(replay.excluded_app_ids(), set())

    def test_nothing_excluded_by_default(self) -> None:
        with patch.dict(replay.os.environ, {}, clear=True):
            self.assertEqual(replay.excluded_app_ids(), set())


class LogRegex(unittest.TestCase):
    def test_both_texts_shareable(self) -> None:
        for text in ("nothing to restore: all saved windows excluded by appRestoreGhostty=false",
                     "nothing to restore: all saved windows excluded by restoreExcludedApps",
                     "nothing to restore"):
            self.assertTrue(any(r.match(text) for r in restore_log.SHAREABLE_NOTES), text)


class Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "sessions").mkdir()
        self.config = base / "config"
        self.env = {
            "HOME": str(base), "XDG_CONFIG_HOME": str(self.config),
            "XDG_STATE_HOME": str(base / "state"),
            "XDG_RUNTIME_DIR": str(base),
            "OMASESSION_SESSION_DIR": str(base / "sessions"),
            "HYPRLAND_INSTANCE_SIGNATURE": "sig", "PATH": "/usr/bin:/bin",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(BIN), *args], env=self.env, capture_output=True,
                              text=True, timeout=60)

    def cfg(self) -> dict:
        return json.loads((self.config / "omasession" / "config.json").read_text())

    def test_set_normalizes_and_clears(self) -> None:
        r = self.cli("config", "set", "restoreExcludedApps", "zed,ghostty,zed")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cfg()["restoreExcludedApps"], "ghostty,zed")
        r = self.cli("config", "set", "restoreExcludedApps", "")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cfg()["restoreExcludedApps"], "")

    def test_set_rejects_unknown_ids(self) -> None:
        r = self.cli("config", "set", "restoreExcludedApps", "zed,nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nope", r.stderr)
        self.assertIn("google-chrome", r.stderr)

    def test_set_without_value_is_usage_error(self) -> None:
        r = self.cli("config", "set", "restoreExcludedApps")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("usage", r.stderr)

    def test_set_empty_value_for_other_keys(self) -> None:
        r = self.cli("config", "set", "terminalPrograms", "")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cfg()["terminalPrograms"], "")

    def restore_with_config(self, text):
        (self.config / "omasession").mkdir(parents=True, exist_ok=True)
        if text is not None:
            (self.config / "omasession" / "config.json").write_text(text)
        (Path(self.env["OMASESSION_SESSION_DIR"]) / "last.toml").write_text("")
        return self.cli("restore")

    def test_restore_stops_when_the_config_cannot_be_read(self) -> None:
        for bad in ('{"restoreExcludedApps":', "x" * 5, "", "\n\n", "null", "[]",
                    '{"restoreExcludedApp\0":"google-chrome"}', "\xff\xfe{}",
                    '{"restoreExcludedApps":NaN}',
                    "x" * 200000,
                    " " * (8 * 1024 * 1024 + 1)):
            r = self.restore_with_config(bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn("exclusion list", r.stderr)
            self.assertIn("refusing to restore until config.json can be read", r.stderr)

    def test_restore_goes_on_when_the_config_is_missing_or_valid(self) -> None:
        for good in (None, '{"restoreExcludedApps":"zed"}', '{}'):
            r = self.restore_with_config(good)
            self.assertNotIn("refusing to restore until config.json", r.stderr, good)
            self.assertIn("nothing to restore", r.stdout + r.stderr, good)

    def test_status_reports_an_unreadable_config(self) -> None:
        (self.config / "omasession").mkdir(parents=True, exist_ok=True)
        path = self.config / "omasession" / "config.json"
        for text, readable in ((None, True), ("{}", True),
                               ('{"restoreExcludedApps":"zed"}', True),
                               ("{", False), ("", False), ("\n", False),
                               ("null", False), ('{"restoreExcludedApp\0":"x"}', False),
                               ("x" * 200000, False),
                               ('{"restoreExcludedApps":"zed","pad":"' + "x" * 200000 + '"}', True), ("x" * (8 * 1024 * 1024 + 1), False)):
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(text)
            status = self.status()
            self.assertIs(status["configReadable"], readable, repr(text)[:30])
            if text and text.startswith('{"restoreExcludedApps":"zed","pad"'):
                self.assertEqual(status["excludedApps"], ["zed"])
            if not readable:
                self.assertEqual(status["excludedApps"], [])

    def test_restore_app_ignores_an_unreadable_config(self) -> None:
        (self.config / "omasession").mkdir(parents=True, exist_ok=True)
        (self.config / "omasession" / "config.json").write_text("{")
        r = self.cli("restore-app", "nope")
        self.assertNotIn("refusing to restore until config.json", r.stderr)

    def test_restore_app_lists_valid_ids(self) -> None:
        r = self.cli("restore-app", "nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("zed", r.stderr)
        self.assertIn("ghostty", r.stderr)

    def status(self) -> dict:
        r = self.cli("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_status_shape_default(self) -> None:
        st = self.status()
        self.assertEqual([a["id"] for a in st["apps"]], list(apps.IDS))
        self.assertEqual(st["excludedApps"], [])
        self.assertTrue(all(a["restoreEnabled"] for a in st["apps"]))
        self.assertEqual(set(st["apps"][0]), {"id", "label", "kind", "installed",
                                              "captured", "restoreEnabled"})
        self.assertIs(st["appRestoreGhostty"], True)
        self.assertIn("appAvailability", st)

    def test_status_reflects_exclusion_and_legacy(self) -> None:
        self.cli("config", "set", "restoreExcludedApps", "zed")
        st = self.status()
        self.assertEqual(st["excludedApps"], ["zed"])
        self.assertIs(st["appRestoreGhostty"], True)
        zed = next(a for a in st["apps"] if a["id"] == "zed")
        self.assertIs(zed["restoreEnabled"], False)
        self.cli("config", "set", "restoreExcludedApps", "")
        self.cli("config", "set", "appRestoreGhostty", "false")
        self.assertEqual(self.status()["excludedApps"], [])  # key present wins
        (self.config / "omasession" / "config.json").write_text('{"appRestoreGhostty": false}')
        st = self.status()
        self.assertEqual(st["excludedApps"], ["ghostty"])
        self.assertIs(st["appRestoreGhostty"], False)

    def test_status_captured(self) -> None:
        (Path(self.env["OMASESSION_SESSION_DIR"]) / "last.toml").write_text(
            '[session]\nname = "last"\n\n[[window]]\napp_id = "dev.zed.Zed"\n'
            'launch_cmd = "zeditor"\nworkspace = "2"\n')
        st = self.status()
        zed = next(a for a in st["apps"] if a["id"] == "zed")
        self.assertIs(zed["captured"], True)


if __name__ == "__main__":
    unittest.main()
