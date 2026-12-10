#!/usr/bin/env python3
"""Which Ghostty window each shell belongs to, asked of Ghostty itself.

Ghostty's GTK build serves every window from one process (single-instance
mode, which is also what makes a new window open fast), so the shells of all
its windows are siblings under one pid and /proc cannot say which is whose.
The window title cannot either: whatever runs in the terminal sets it to
anything it likes, so reading a folder out of it is a guess.

Ghostty does know. Each terminal (a "surface") has an ID, exported to the
shell it starts as GHOSTTY_SURFACE_ID, and Ghostty's D-Bus action
present-surface takes that ID and asks the compositor to activate the
surface's window. While Hyprland's misc:focus_on_activate is off the request
moves no focus: Hyprland marks the window urgent instead and reports
urgent>>ADDRESS on its event socket. The focused window is never marked
urgent, so a surface that reports nothing is in the focused window.

The answer is cached by window address. An address and a surface ID both last
as long as their window, so each surface is asked about once, when it first
shows up; the directory itself is always read fresh from the shell.

Measured 2026-12-10 on Ghostty 1.4.0 and Hyprland 0.57.2: three windows of one
Ghostty process, all titled by the program running in them, each mapped to
its own surface, with the focused window unchanged throughout. With
focus_on_activate left on, the same request focused the window on some calls
and not on others, so it is switched off for the few hundred milliseconds the
questions take and restored after.

    ghostty_surfaces.py update   < hyprctl clients -j   (session-save.sh)
    ghostty_surfaces.py show                             (the cached map)
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import safe_fs  # noqa: E402

GHOSTTY_CLASSES = {"com.mitchellh.ghostty", "ghostty"}
BUS_NAME = "com.mitchellh.ghostty"
OBJECT_PATH = "/com/mitchellh/ghostty"
CACHE_NAME = "ghostty-surfaces.json"
ENV_KEY = b"GHOSTTY_SURFACE_ID="
# How long to wait for the urgent event of one surface. It arrived in 10-20 ms
# on the machine above; only a surface in the focused window waits it out.
ANSWER_TIMEOUT = 0.5


def state_dir() -> Path:
    explicit = os.environ.get("OMASESSION_STATE_DIR")
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "omasession"


# ── the process side ─────────────────────────────────────────────────────────

def _children(pid) -> list[str]:
    kids: list[str] = []
    try:
        for task in Path(f"/proc/{pid}/task").iterdir():
            try:
                kids.extend((task / "children").read_text().split())
            except OSError:
                continue
    except OSError:
        pass
    return kids


def surface_of(pid) -> str | None:
    """The GHOSTTY_SURFACE_ID a process was started with, or None."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for entry in environ.split(b"\0"):
        if entry.startswith(ENV_KEY):
            value = entry[len(ENV_KEY):].decode(errors="replace").strip()
            return value or None
    return None


def live_surfaces(pid: int) -> dict[str, str]:
    """Every surface of one Ghostty process: {surface ID: its top process}.

    The top process is the first descendant carrying the ID, normally the
    shell. Its own children inherit the same ID (a program started from that
    shell), so the walk stops there.
    """
    found: dict[str, str] = {}
    queue = [(str(pid), 0)]
    seen: set[str] = set()
    while queue:
        current, depth = queue.pop(0)
        if current in seen or depth > 3:
            continue
        seen.add(current)
        for kid in _children(current):
            sid = surface_of(kid)
            if sid:
                found.setdefault(sid, kid)
            else:
                queue.append((kid, depth + 1))
    return found


# ── the cache ────────────────────────────────────────────────────────────────

def load(directory: Path | None = None) -> dict[str, list[str]]:
    """{window address: [surface IDs]} as last written, or {}."""
    directory = directory or state_dir()
    try:
        fd = safe_fs.open_dir_chain(str(directory), create=False)
    except (OSError, ValueError):
        return {}
    try:
        raw = safe_fs.read_bytes(fd, CACHE_NAME)
    except (OSError, ValueError):
        raw = None
    finally:
        os.close(fd)
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        return {}
    windows = doc.get("windows") if isinstance(doc, dict) else None
    if not isinstance(windows, dict):
        return {}
    return {str(a): [str(s) for s in sids] for a, sids in windows.items()
            if isinstance(sids, list)}


def store(windows: dict[str, list[str]], directory: Path | None = None) -> None:
    directory = directory or state_dir()
    fd = safe_fs.open_dir_chain(str(directory), create=True)
    try:
        body = json.dumps({"windows": windows}, indent=2, sort_keys=True) + "\n"
        safe_fs.write_bytes(fd, CACHE_NAME, body.encode())
    finally:
        os.close(fd)


def surfaces_of_window(address: str, directory: Path | None = None) -> list[str]:
    return load(directory).get(address, [])


# ── asking Ghostty ───────────────────────────────────────────────────────────

def bus_owner_pid() -> int | None:
    """The pid of the Ghostty process that owns the D-Bus name, if any.

    present-surface reaches only that process, so only its surfaces can be
    asked about; a Ghostty started with its own --class has a bus name of its
    own and is left out.
    """
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session", "-d", "org.freedesktop.DBus",
             "-o", "/org/freedesktop/DBus",
             "-m", "org.freedesktop.DBus.GetConnectionUnixProcessID", BUS_NAME],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # The reply reads "(uint32 1718794,)": the pid is the last number.
    match = re.search(r"(\d+)\D*$", out.stdout)
    return int(match.group(1)) if out.returncode == 0 and match else None


def present(sid: str) -> bool:
    try:
        number = int(sid, 16) if sid.lower().startswith("0x") else int(sid)
    except ValueError:
        return False
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session", "-d", BUS_NAME, "-o", OBJECT_PATH,
             "-m", "org.gtk.Actions.Activate", "present-surface",
             f"[<uint64 {number}>]", "{}"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def _hyprctl(*args: str) -> str:
    try:
        out = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout


def focus_on_activate() -> bool | None:
    try:
        value = json.loads(_hyprctl("getoption", "misc:focus_on_activate", "-j") or "{}")
    except ValueError:
        return None
    if "bool" in value:
        return bool(value["bool"])
    if "int" in value:
        return bool(value["int"])
    return None


def set_focus_on_activate(value: bool) -> bool:
    lua = f"hl.config({{misc={{focus_on_activate={'true' if value else 'false'}}}}})"
    _hyprctl("repl", lua)
    return focus_on_activate() is value


def event_socket() -> socket.socket | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not signature:
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(f"{runtime}/hypr/{signature}/.socket2.sock")
    except OSError:
        sock.close()
        return None
    return sock


class Events:
    """Hyprland's event socket, read one line at a time with a deadline."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = b""

    def drain(self) -> None:
        self.sock.setblocking(False)
        try:
            while self.sock.recv(65536):
                pass
        except (BlockingIOError, OSError):
            pass
        self.buffer = b""

    def urgent(self, wanted: set[str], timeout: float) -> str | None:
        """The first urgent>>ADDRESS for one of the wanted addresses, or None."""
        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                kind, _, data = line.decode(errors="replace").partition(">>")
                if kind == "urgent":
                    address = "0x" + data.strip().removeprefix("0x")
                    if address in wanted:
                        return address
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, BlockingIOError):
                return None
            except OSError:
                return None
            if not chunk:
                return None
            self.buffer += chunk


def ask(sids: list[str], wanted: set[str], events: Events,
        present_fn=present, timeout: float = ANSWER_TIMEOUT) -> dict[str, str | None]:
    """{surface ID: the window address it reported, or None for no answer}."""
    answers: dict[str, str | None] = {}
    events.drain()
    for sid in sids:
        answers[sid] = events.urgent(wanted, timeout) if present_fn(sid) else None
    return answers


def assign(answers: dict[str, str | None], active: str | None) -> dict[str, list[str]]:
    """Turn the answers into {window address: [surface IDs]}.

    A surface that reported nothing is in the focused window: Hyprland marks
    every other window urgent on request, never the focused one. The caller
    passes active only when that holds (the focused window is one of this
    Ghostty's and has nothing placed yet); otherwise it is None and a silent
    surface stays unplaced.
    """
    windows: dict[str, list[str]] = {}
    for sid, address in answers.items():
        address = address or active
        if address:
            windows.setdefault(address, []).append(sid)
    return windows


def update(clients: list[dict], directory: Path | None = None,
           owner=bus_owner_pid, live=live_surfaces, connect=event_socket,
           present_fn=present, get_option=focus_on_activate,
           set_option=set_focus_on_activate, active_window=None) -> dict[str, list[str]]:
    """Refresh the cached map for the Ghostty windows on screen and return it.

    Only surfaces the cache does not already place are asked about, so a
    desktop that has not changed costs two /proc walks and no D-Bus call.
    """
    cached = load(directory)
    pid = owner()
    ghostty = [c for c in clients
               if c.get("class") in GHOSTTY_CLASSES and c.get("mapped", True)]
    if not pid:
        return {}
    mine = {c["address"] for c in ghostty if int(c.get("pid") or 0) == pid}
    surfaces = live(pid)
    if not mine or not surfaces:
        if cached:
            store({}, directory)
        return {}

    kept = {address: [s for s in sids if s in surfaces]
            for address, sids in cached.items() if address in mine}
    kept = {address: sids for address, sids in kept.items() if sids}
    placed = {s for sids in kept.values() for s in sids}
    unknown = sorted(s for s in surfaces if s not in placed)

    if unknown and len(mine) > 1:
        active = active_window() if active_window else _active_address()
        sock = connect()
        original = get_option() if sock else None
        if sock and original is not None:
            try:
                if not original or set_option(False):
                    answers = ask(unknown, mine, Events(sock), present_fn)
                    # Silence means "in the focused window" only while that
                    # window has no surface placed yet. Once it has one, a
                    # silent surface may be one without a window of its own
                    # (the quick terminal), so it is left unplaced.
                    focused = active if active in mine and active not in kept else None
                    for address, sids in assign(answers, focused).items():
                        kept.setdefault(address, []).extend(sids)
            finally:
                if original:
                    set_option(True)
                sock.close()
    elif unknown and len(mine) == 1:
        # One window: every surface of this process is in it, no question needed.
        kept.setdefault(next(iter(mine)), []).extend(unknown)

    if kept != cached:
        store(kept, directory)
    return kept


def _active_address() -> str | None:
    try:
        return json.loads(_hyprctl("activewindow", "-j") or "{}").get("address")
    except ValueError:
        return None


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else ""
    if command == "update":
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        try:
            clients = json.loads(raw) if raw.strip() else json.loads(_hyprctl("clients", "-j") or "[]")
        except ValueError:
            print("ghostty-surfaces: cannot parse the client list", file=sys.stderr)
            return 1
        windows = update(clients)
        print(f"ghostty-surfaces: {sum(len(s) for s in windows.values())} surface(s) "
              f"in {len(windows)} window(s)")
        return 0
    if command == "show":
        print(json.dumps(load(), indent=2, sort_keys=True))
        return 0
    print("usage: ghostty_surfaces.py update|show", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
