#!/usr/bin/env python3
"""Apps that reopen their own saved windows when started cold.

The 2026-12-09 reboot of an Asahi laptop (plain `systemctl reboot`): Zed, with
restore_on_startup = "last_session", reopened both saved windows itself. The
restore had already started `zed` once and moved on at the first window, so
for the second saved window it saw nothing to adopt, ran `zed` again, and Zed
added an "empty project" window next to the two it had restored.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import replay  # noqa: E402

ZED = "dev.zed.Zed"


def window(address: str, title: str, app: str = ZED) -> dict:
    return {"address": address, "class": app, "title": title, "mapped": True,
            "workspace": {"id": 3, "name": "3"}}


class FakeDesktop:
    """A compositor whose `exec_cmd` maps whatever the next launch opens."""

    def __init__(self, launches: list[list[dict]], start: list[dict] | None = None):
        self.windows = list(start or [])
        self.launches = list(launches)
        self.started = 0

    def mapped(self) -> list[dict]:
        return list(self.windows)

    def dispatch(self, method: str, *args, **kwargs) -> str:
        if method == "exec_cmd":
            self.started += 1
            self.windows.extend(self.launches.pop(0) if self.launches else [])
        return "ok"


class SelfRestore(unittest.TestCase):
    def run_restore(self, desktop: FakeDesktop, specs: list[dict]) -> str:
        out = io.StringIO()
        placed: dict[str, str] = {}
        with patch.object(replay, "mapped", desktop.mapped), \
             patch.object(replay, "dispatch", desktop.dispatch), \
             patch.object(replay, "place",
                          lambda addr, spec: placed.__setitem__(spec["title"], addr)), \
             patch.object(replay, "POLL", 0.01), \
             patch.object(replay, "OWN_RESTORE_QUIET", 0.1), \
             contextlib.redirect_stdout(out):
            claimed: set[str] = set()
            replay.reserve_existing(specs, desktop.mapped())
            for i, spec in enumerate(specs, start=1):
                replay.restore(spec, claimed, i, len(specs),
                               replay.later_launches(specs, i))
        self.placed = placed
        return out.getvalue()

    def specs(self, *titles: str, app: str = ZED) -> list[dict]:
        return [{"app_id": app, "title": t, "launch_cmd": "zed", "workspace": "3"}
                for t in titles]

    def test_windows_the_app_reopened_are_adopted_not_launched_again(self) -> None:
        desktop = FakeDesktop([
            [window("0xa", "Goldmine — night-run.md"), window("0xb", ".pi — in-flight.txt")],
            [window("0xe", "empty project")],
        ])

        log = self.run_restore(desktop, self.specs(".pi — in-flight.txt",
                                                   "Goldmine — night-run.md"))

        self.assertEqual(desktop.started, 1)
        self.assertEqual(self.placed, {".pi — in-flight.txt": "0xb",
                                       "Goldmine — night-run.md": "0xa"})
        self.assertIn("reopened 1 more saved window(s) itself", log)
        self.assertIn("adopted existing window", log)

    def test_an_app_that_reopens_nothing_is_launched_per_window(self) -> None:
        desktop = FakeDesktop([[window("0xa", "~", "com.mitchellh.ghostty")],
                               [window("0xb", "~", "com.mitchellh.ghostty")]])

        log = self.run_restore(desktop, self.specs("~", "~", app="com.mitchellh.ghostty"))

        self.assertEqual(desktop.started, 2)
        self.assertNotIn("itself", log)

    def test_an_app_already_running_is_not_waited_for(self) -> None:
        running = window("0xr", "scratch")
        desktop = FakeDesktop([[window("0xa", "one")], [window("0xb", "two")]],
                              start=[running])
        specs = self.specs("scratch", "one", "two")

        with patch.object(replay, "wait_for_own_restore",
                          side_effect=AssertionError("waited")):
            self.run_restore(desktop, specs)

        self.assertEqual(desktop.started, 2)
        self.assertEqual(self.placed, {"scratch": "0xr", "one": "0xa", "two": "0xb"})

    def test_a_partial_self_restore_still_launches_for_the_rest(self) -> None:
        desktop = FakeDesktop([
            [window("0xa", "one"), window("0xb", "two")],
            [window("0xc", "three")],
        ])

        self.run_restore(desktop, self.specs("one", "two", "three"))

        self.assertEqual(desktop.started, 2)
        self.assertEqual(self.placed, {"one": "0xa", "two": "0xb", "three": "0xc"})

    def test_partial_self_restore_keeps_exact_matches_for_later_specs(self) -> None:
        desktop = FakeDesktop([
            [window("0xa", "two"), window("0xb", "three")],
            [window("0xc", "late")],
        ])

        self.run_restore(desktop, self.specs("one", "two", "three"))

        self.assertEqual(desktop.started, 2)
        self.assertEqual(self.placed, {"one": "0xc", "two": "0xa", "three": "0xb"})

    def test_wait_returns_the_live_address_when_a_window_is_replaced(self) -> None:
        old = window("0xa", "loading")
        new = window("0xb", "project")
        snapshots = itertools.chain([[old]], itertools.repeat([new]))
        elapsed = 0.0

        def sleep(delay: float) -> None:
            nonlocal elapsed
            elapsed += delay

        with (
            patch.object(replay, "mapped", side_effect=snapshots),
            patch.object(replay.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(replay.time, "sleep", side_effect=sleep),
            patch.object(replay, "POLL", 1.0),
        ):
            found = replay.wait_for_own_restore(ZED, set(), 2)

        self.assertEqual(found, [new])
        self.assertEqual(elapsed, 4.0)

    def test_exact_matches_are_kept_when_the_app_reopens_extra_windows(self) -> None:
        desktop = FakeDesktop([
            [window("0xe", "scratch"), window("0xa", "one"), window("0xb", "two")],
        ])

        self.run_restore(desktop, self.specs("one", "two"))

        self.assertEqual(desktop.started, 1)
        self.assertEqual(self.placed, {"one": "0xa", "two": "0xb"})


if __name__ == "__main__":
    unittest.main()
