"""Bringing back the conversation a terminal's tmux pane was running (plan 007).

The host runs `foot -- tmux new -A -s N` with `claude` in the session's one
pane. After a reboot tmux is empty, so the save has to record which Claude Code
conversation each pane held and the restore has to reopen it with
`claude --resume <id>`, in the same pane, with no flag of the old process.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import capture  # noqa: E402
import resolve as R  # noqa: E402

SESSION_ID = "9950dff3-aa59-4480-96df-5309ffaa7232"
SHELL_PID, CLAUDE_PID = 37796, 65604
START = "44704"


def tmux_panes(*panes: tuple[int, str]):
    """A fake `tmux list-panes -s`: one (pane_pid, path) per pane."""
    out = "".join(f"{pid}\t{path}\n" for pid, path in panes)

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


class Host:
    """A claude config dir and a /proc, both fake, around one pane."""

    def __init__(self, test: unittest.TestCase, *, fg: int = CLAUDE_PID,
                 comm: str = "claude", start: str = START,
                 transcript: bool = True, sessions_json: bool = True,
                 parents: dict[int, int] | None = None):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        sessions = self.dir / "sessions"
        sessions.mkdir()
        if sessions_json:
            (sessions / f"{CLAUDE_PID}.json").write_text(json.dumps({
                "pid": CLAUDE_PID, "sessionId": SESSION_ID,
                "cwd": "/home/me/work", "procStart": START,
                "name": "private conversation name"}))
        if transcript:
            project = self.dir / "projects" / "-home-me-work"
            project.mkdir(parents=True)
            (project / f"{SESSION_ID}.jsonl").write_text("{}\n")
        self.fg, self.comm, self.start = fg, comm, start
        self.parents = parents or {CLAUDE_PID: SHELL_PID, SHELL_PID: 30238}
        patchers = [
            patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.dir)}),
            patch.object(R, "_tpgid", lambda pid: self.fg),
            patch.object(R, "_comm", self._comm),
            patch.object(R, "_proc_start", lambda pid: self.start),
            patch.object(R, "_parent", lambda pid: self.parents.get(int(pid))),
        ]
        for p in patchers:
            p.start()
            test.addCleanup(p.stop)

    def _comm(self, pid) -> str:
        return {str(SHELL_PID): "bash", str(CLAUDE_PID): self.comm,
                "30238": "tmux: server", "7": "herdr"}.get(str(pid), "")


class TmuxAgent(unittest.TestCase):
    def find(self, *panes):
        panes = panes or ((SHELL_PID, "/home/me/work"),)
        with patch.object(R.subprocess, "run", tmux_panes(*panes)):
            return R.tmux_agent("6")

    def test_the_conversation_of_a_single_pane_session_is_found(self) -> None:
        Host(self)
        agent, why = self.find()
        self.assertEqual(agent, {"kind": "claude", "session": SESSION_ID,
                                 "cwd": "/home/me/work", "shell": "bash"}, why)

    def test_a_reused_pid_is_not_the_conversation(self) -> None:
        """procStart differs from /proc: the json belongs to a dead process."""
        Host(self, start="99999")
        agent, why = self.find()
        self.assertIsNone(agent)
        self.assertIn("another process", why)

    def test_no_json_for_the_pid_means_no_guess(self) -> None:
        Host(self, sessions_json=False)
        agent, why = self.find()
        self.assertIsNone(agent)
        self.assertIn("no claude session file", why)

    def test_a_conversation_with_no_message_yet_cannot_be_resumed(self) -> None:
        """`claude --resume` answers "No conversation found" without a transcript."""
        Host(self, transcript=False)
        agent, why = self.find()
        self.assertIsNone(agent)
        self.assertIn("no transcript", why)

    def test_the_shell_prompt_is_not_an_agent(self) -> None:
        Host(self, fg=SHELL_PID)
        agent, _ = self.find()
        self.assertIsNone(agent)

    def test_a_program_outside_the_list_is_left_alone(self) -> None:
        Host(self, comm="python")
        agent, why = self.find()
        self.assertIsNone(agent)
        self.assertIn("not a program we resume", why)

    def test_a_session_with_several_panes_is_logged_not_guessed(self) -> None:
        Host(self)
        agent, why = self.find((SHELL_PID, "/a"), (SHELL_PID + 1, "/b"))
        self.assertIsNone(agent)
        self.assertIn("2 panes", why)

    def test_a_pane_under_herdr_is_left_to_herdr(self) -> None:
        Host(self, parents={CLAUDE_PID: SHELL_PID, SHELL_PID: 7})
        agent, why = self.find()
        self.assertIsNone(agent)
        self.assertIn("herdr", why)

    def test_a_hostile_session_id_is_not_trusted(self) -> None:
        host = Host(self)
        path = host.dir / "sessions" / f"{CLAUDE_PID}.json"
        data = json.loads(path.read_text())
        data["sessionId"] = "x; rm -rf ~"
        path.write_text(json.dumps(data))
        agent, why = self.find()
        self.assertIsNone(agent)
        self.assertIn("session id", why)

    def test_a_missing_tmux_server_is_no_agent(self) -> None:
        Host(self)
        with patch.object(R.subprocess, "run", side_effect=OSError):
            agent, why = R.tmux_agent("6")
        self.assertIsNone(agent)
        self.assertIn("tmux", why)


class ClaudeFileRead(unittest.TestCase):
    """The session file is read the way an untrusted path should be: only a
    regular file, never past the cap, and never blocking the save."""

    def lookup(self):
        def stuck(*_):
            raise AssertionError("the lookup blocked on the session file")
        old = signal.signal(signal.SIGALRM, stuck)
        signal.alarm(5)
        try:
            return R.claude_conversation(CLAUDE_PID)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_a_fifo_in_place_of_the_file_does_not_block(self) -> None:
        host = Host(self, sessions_json=False)
        os.mkfifo(host.dir / "sessions" / f"{CLAUDE_PID}.json")
        found, why = self.lookup()
        self.assertIsNone(found)
        self.assertIn("regular file", why)

    def test_a_symlink_in_place_of_the_file_is_refused(self) -> None:
        host = Host(self, sessions_json=False)
        target = host.dir / "elsewhere.json"
        target.write_text("{}")
        (host.dir / "sessions" / f"{CLAUDE_PID}.json").symlink_to(target)
        found, why = self.lookup()
        self.assertIsNone(found)

    def test_a_file_over_the_cap_is_not_read(self) -> None:
        host = Host(self, sessions_json=False)
        (host.dir / "sessions" / f"{CLAUDE_PID}.json").write_text(
            "x" * (R.MAX_AGENT_JSON + 1))
        found, why = self.lookup()
        self.assertIsNone(found)
        self.assertIn("larger", why)

    def test_the_read_itself_is_bounded(self) -> None:
        """A file that grows after the size check must not be read whole."""
        host = Host(self)
        path = host.dir / "sessions" / f"{CLAUDE_PID}.json"
        reads = []
        real = os.read

        def spy(fd, n):
            reads.append(n)
            return real(fd, n)
        with patch.object(R.os, "read", spy):
            found, _ = self.lookup()
        self.assertEqual(found["session"], SESSION_ID)
        self.assertTrue(reads and max(reads) <= R.MAX_AGENT_JSON + 1, reads)


class WithAgent(unittest.TestCase):
    AGENT = {"kind": "claude", "session": SESSION_ID, "cwd": "/home/me/work",
             "shell": "bash"}
    ARGV = ["foot", "--working-directory=/home/me/work", "--", "tmux", "new",
            "-A", "-s", "6"]

    def test_the_resume_command_carries_only_the_id_and_the_cwd(self) -> None:
        argv = R.with_agent(self.ARGV, self.AGENT)
        self.assertEqual(argv[:len(self.ARGV)], self.ARGV)
        self.assertEqual(argv[len(self.ARGV):len(self.ARGV) + 2],
                         ["-c", "/home/me/work"])
        script = argv[-1]
        self.assertEqual(script, f"bash -ic 'claude --resume {SESSION_ID}; exec bash'")
        self.assertNotIn("--dangerously", " ".join(argv))

    def test_a_launch_that_is_not_a_plain_tmux_attach_is_untouched(self) -> None:
        for argv in (["foot", "--", "btop"],
                     ["foot", "--", "tmux", "attach"],
                     ["foot", "--", "tmux", "new", "-A", "-s", "6", "htop"],
                     ["foot"]):
            with self.subTest(argv):
                self.assertIsNone(R.with_agent(argv, self.AGENT))

    def test_a_relative_cwd_is_refused(self) -> None:
        agent = {**self.AGENT, "cwd": "work"}
        self.assertIsNone(R.with_agent(self.ARGV, agent))


class CaptureAgent(unittest.TestCase):
    def capture(self, agent):
        window = {"address": "0xa", "class": "foot", "title": "t", "pid": 100,
                  "mapped": True, "workspace": {"id": 2}, "monitor": 0}
        resolved = {"argv": list(WithAgent.ARGV), "tmux_session": "6",
                    "cwd": "/home/me/work"}
        with patch.object(capture, "hyprctl_json", return_value=[]), \
             patch.object(capture.R, "desktop_index", return_value={}), \
             patch.object(capture.R, "resolve", return_value=resolved), \
             patch.object(capture.R, "tmux_agent", return_value=agent), \
             patch.object(capture, "layout_slot_order", return_value={}), \
             patch.object(capture, "program_windows", return_value={}):
            return capture.capture("last", clients=[window])

    def test_a_saved_window_keeps_the_conversation_it_held(self) -> None:
        toml = self.capture(({**WithAgent.AGENT}, "ok"))
        self.assertIn(f"claude --resume {SESSION_ID}", toml)
        self.assertIn('agent = "claude"', toml)
        self.assertIn(f'agent_session = "{SESSION_ID}"', toml)

    def test_no_agent_leaves_the_window_as_it_was(self) -> None:
        toml = self.capture((None, "at the prompt"))
        self.assertNotIn("--resume", toml)
        self.assertNotIn("agent", toml)
        self.assertIn("tmux", toml)


if __name__ == "__main__":
    unittest.main()
