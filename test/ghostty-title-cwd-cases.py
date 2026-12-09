#!/usr/bin/env python3
"""Ghostty single-instance: telling sibling shells apart by window title.

Every Ghostty window opened from the launcher can share one GTK process, so
child_cwd() sees several shells under one pid. The 2026-12-09 reboot on an
Asahi laptop lost all four terminal folders this way: the titles were
`…/personal/github/pc-tenant` and other shortened paths the title fallback
did not know.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import resolve  # noqa: E402

HOME = str(Path.home())
SHELLS = {
    "11": f"{HOME}/personal/github/pc-tenant",
    "12": f"{HOME}/open-source/github/pi-subagents-tintinweb",
    "13": f"{HOME}/open-source/github/pi-napkin",
    "14": f"{HOME}/.omarchy",
}


def fake_tree(shells: dict[str, str]):
    """One terminal pid (10) with one zsh child per entry."""
    children = lambda pid: list(shells) if str(pid) == "10" else []
    comm = lambda pid: "zsh" if pid in shells else "ghostty"
    readlink = lambda path: shells[path.split("/")[2]]
    return (patch.object(resolve, "_children", side_effect=children),
            patch.object(resolve, "_comm", side_effect=comm),
            patch.object(resolve.os, "readlink", side_effect=readlink))


class GhosttyTitleCwdCases(unittest.TestCase):
    def cwd(self, title: str, shells: dict[str, str] = SHELLS):
        a, b, c = fake_tree(shells)
        with a, b, c:
            return resolve.child_cwd(10, title, allow_title=True)

    def test_shortened_paths_from_the_reboot_each_find_their_folder(self) -> None:
        for title, want in (
            ("…/personal/github/pc-tenant", SHELLS["11"]),
            ("…/open-source/github/pi-subagents-tintinweb", SHELLS["12"]),
            ("…/open-source/github/pi-napkin", SHELLS["13"]),
        ):
            with self.subTest(title=title):
                self.assertEqual(self.cwd(title), (want, "live shell directory matched by Ghostty title"))

    def test_an_app_title_ending_in_another_shells_folder_refuses(self) -> None:
        cwd, why = self.cwd("π - wifi-reboot - .omarchy")
        self.assertIsNone(cwd)
        self.assertIn("cannot tell which one", why)

    def test_a_truncated_tail_shared_by_two_shells_still_refuses(self) -> None:
        shells = {"11": f"{HOME}/open-source/github/pi-napkin",
                  "12": f"{HOME}/personal/github/pi-napkin"}
        cwd, why = self.cwd("…/github/pi-napkin", shells)
        self.assertIsNone(cwd)
        self.assertIn("cannot tell which one", why)
        self.assertEqual(self.cwd("…/personal/github/pi-napkin", shells)[0], shells["12"])

    def test_a_tail_must_be_whole_path_components(self) -> None:
        self.assertFalse(resolve._title_names_cwd("…/napkin", f"{HOME}/src/pi-napkin"))
        self.assertTrue(resolve._title_names_cwd("…/pi-napkin", f"{HOME}/src/pi-napkin"))

    def test_the_bare_path_and_prompt_forms(self) -> None:
        self.assertTrue(resolve._title_names_cwd("~", HOME))
        self.assertTrue(resolve._title_names_cwd("~/src/app", f"{HOME}/src/app"))
        self.assertTrue(resolve._title_names_cwd("/srv/data", "/srv/data"))
        self.assertTrue(resolve._title_names_cwd("pier@alarm:~/src/app", f"{HOME}/src/app"))
        self.assertTrue(resolve._title_names_cwd("zsh | app", f"{HOME}/src/app"))
        self.assertFalse(resolve._title_names_cwd("~/src/app2", f"{HOME}/src/app"))
        self.assertFalse(resolve._title_names_cwd("vim notes.md", f"{HOME}/src/app"))

    def test_without_the_title_fallback_it_still_refuses(self) -> None:
        a, b, c = fake_tree(SHELLS)
        with a, b, c:
            cwd, why = resolve.child_cwd(10, "…/personal/github/pc-tenant", allow_title=False)
        self.assertIsNone(cwd)
        self.assertIn("4 shells", why)


if __name__ == "__main__":
    unittest.main()
