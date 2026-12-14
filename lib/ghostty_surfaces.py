#!/usr/bin/env python3
"""Map Ghostty surfaces for an explicitly requested save.

Presenting a surface can change the selected tab or split, or move focus.
Only manual probes call Ghostty. The map stays with that save because a tab
can move between existing windows while keeping its surface ID.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from pathlib import Path


GHOSTTY_CLASSES = ("com.mitchellh.ghostty", "ghostty")
BUS_NAME = "com.mitchellh.ghostty"
OBJECT_PATH = "/com/mitchellh/ghostty"
MAP_ENV = "OMASESSION_GHOSTTY_SURFACE_MAP"
SURFACE_ID = re.compile(r"0x[0-9a-fA-F]{1,16}")
ADDRESS = re.compile(r"(?:0x)?([0-9a-fA-F]{1,16})")
MAX_MAP_BYTES = 32 * 1024
MAX_CLIENT_BYTES = 4 * 1024 * 1024
COMMAND_TIMEOUT = 1.5
ANSWER_TIMEOUT = 0.5
PROBE_TIMEOUT = 10.0


def window_address(value: object) -> str | None:
    match = ADDRESS.fullmatch(value) if isinstance(value, str) else None
    if match and int(match[1], 16):
        return f"{int(match[1], 16):#x}"
    return None


def surfaces_of_window(address: str) -> list[str]:
    """Return the surface IDs from the current save's probe, if any."""
    raw = os.environ.get(MAP_ENV, "")
    if not raw or len(raw) > MAX_MAP_BYTES:
        return []
    try:
        mapping = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    matches = mapping.get(window_address(address)) if isinstance(mapping, dict) else None
    if not isinstance(matches, list):
        return []
    return [sid for sid in matches if isinstance(sid, str) and SURFACE_ID.fullmatch(sid)]


def _children(pid: int | str) -> set[str]:
    kids: set[str] = set()
    try:
        for task in Path(f"/proc/{pid}/task").iterdir():
            try:
                kids.update(value for value in (task / "children").read_text().split()
                            if value.isascii() and value.isdigit())
            except OSError:
                continue
    except OSError:
        pass
    return kids


def surface_of(pid: int | str) -> str | None:
    """The Ghostty surface ID exported to a process when it started."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for entry in environ.split(b"\0"):
        if entry.startswith(b"GHOSTTY_SURFACE_ID="):
            sid = entry.partition(b"=")[2].decode(errors="replace")
            if SURFACE_ID.fullmatch(sid) and int(sid, 16):
                return sid
    return None


def live_surfaces(pid: int) -> set[str]:
    """Find the first descendant carrying each surface ID."""
    found: set[str] = set()
    queue = deque([(pid, 0)])
    seen: set[str] = {str(pid)}
    while queue:
        current, depth = queue.popleft()
        for kid in _children(current) - seen:
            seen.add(kid)
            sid = surface_of(kid)
            if sid:
                found.add(sid)
            elif depth < 3:
                queue.append((kid, depth + 1))
    return found


def _command(*args: str) -> str | None:
    try:
        out = subprocess.run(args, capture_output=True, text=True, errors="replace",
                             timeout=COMMAND_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def bus_owner() -> tuple[str, int] | None:
    """Use the connection's unique D-Bus name so it cannot change mid-probe."""
    call = ("gdbus", "call", "--session", "-d", "org.freedesktop.DBus",
            "-o", "/org/freedesktop/DBus", "-m")
    name_reply = _command(*call, "org.freedesktop.DBus.GetNameOwner", BUS_NAME)
    match = re.fullmatch(r"\('(:[0-9]+\.[0-9]+)',\)\s*", name_reply or "")
    if not match:
        return None
    name = match[1]
    pid_reply = _command(*call, "org.freedesktop.DBus.GetConnectionUnixProcessID", name)
    pid = re.fullmatch(r"\(uint32 ([1-9][0-9]*),\)\s*", pid_reply or "")
    return (name, int(pid[1])) if pid else None


def present(destination: str, sid: str) -> bool:
    value = int(sid, 16)
    return _command("gdbus", "call", "--session", "-d", destination,
                    "-o", OBJECT_PATH, "-m", "org.gtk.Actions.Activate",
                    "present-surface", f"[<uint64 {value}>]", "{}") is not None


def active_window() -> str | None:
    try:
        active = json.loads(_command("hyprctl", "activewindow", "-j") or "{}")
    except ValueError:
        return None
    return window_address(active.get("address")) if isinstance(active, dict) else None


def focus_window(address: str) -> bool:
    address = window_address(address)
    if not address:
        return False
    _command("hyprctl", "repl", f'hl.dispatch(hl.dsp.focus({{window="address:{address}"}}))')
    return active_window() == address


def event_socket() -> socket.socket | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not signature:
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(COMMAND_TIMEOUT)
    try:
        sock.connect(f"{runtime}/hypr/{signature}/.socket2.sock")
    except OSError:
        sock.close()
        return None
    return sock


class Events:
    """Read Hyprland's window focus and urgency events with a deadline."""

    def __init__(self, sock: socket.socket):
        self.sock = sock

    def drain(self) -> bool:
        self.sock.setblocking(False)
        try:
            for _ in range(8):
                if not self.sock.recv(65536):
                    return False
        except BlockingIOError:
            return True
        except OSError:
            pass
        return False

    def activations(self, timeout: float, ignore_focus: str | None = None) -> set[str]:
        deadline = time.monotonic() + timeout
        addresses: set[str] = set()
        buffer = b""
        while (left := deadline - time.monotonic()) > 0:
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(65536)
            except TimeoutError:
                break
            except OSError:
                return set()
            if not chunk:
                return set()
            *lines, buffer = (buffer + chunk).split(b"\n")
            if len(buffer) > 65536:
                return set()
            for line in lines:
                kind, _, value = line.decode(errors="replace").partition(">>")
                if kind not in {"activewindowv2", "urgent"}:
                    continue
                address = window_address(value.strip())
                if address and (kind == "urgent" or address != ignore_focus):
                    addresses.add(address)
            if len(addresses) > 1:
                break
        return addresses


def map_surfaces(clients: list[dict]) -> dict[str, list[str]]:
    """Observe the windows for which Ghostty's probe produces an IPC event."""
    ghostty = [client for client in clients if isinstance(client, dict)
               and client.get("mapped") and client.get("class") in GHOSTTY_CLASSES]
    if not ghostty or not (owner := bus_owner()):
        return {}
    name, pid = owner
    windows = {address for client in ghostty if str(client.get("pid")) == str(pid)
               and (address := window_address(client.get("address")))}
    if not windows or not (surfaces := live_surfaces(pid)) or not (sock := event_socket()):
        return {}

    previous = active_window()
    events = Events(sock)
    deadline = time.monotonic() + PROBE_TIMEOUT
    mapping: dict[str, list[str]] = {}

    def ask(sid: str, ignore_focus: str | None = None) -> set[str] | None:
        if time.monotonic() >= deadline or not events.drain() or not present(name, sid):
            return None
        return events.activations(ANSWER_TIMEOUT, ignore_focus)

    try:
        for sid in sorted(surfaces):
            observed = ask(sid)
            if observed == set() and time.monotonic() < deadline:
                # A request for the already focused window may be silent.
                # Retry the same surface after moving focus away. The deliberate
                # focus event itself provides no evidence about that surface.
                active = active_window()
                other = sorted(windows - {active})
                if active in windows and other and focus_window(other[0]):
                    observed = ask(sid, ignore_focus=other[0])
            if not observed or len(observed) != 1 or not observed <= windows:
                # A late event from a missed request could be mistaken for a
                # reply to the next request. Keep only prior observations.
                break
            address = next(iter(observed))
            mapping.setdefault(address, []).append(sid)
    finally:
        try:
            if previous and active_window() != previous:
                focus_window(previous)
        finally:
            sock.close()
    return mapping


def main(argv: list[str]) -> int:
    if argv[1:] != ["map"]:
        print("usage: ghostty_surfaces.py map < clients.json", file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.read(MAX_CLIENT_BYTES + 1)
        clients = json.loads(raw) if len(raw) <= MAX_CLIENT_BYTES else None
    except (ValueError, RecursionError):
        clients = None
    if not isinstance(clients, list):
        print("ghostty-surfaces: expected a JSON client list", file=sys.stderr)
        return 2
    print(json.dumps(map_surfaces(clients), sort_keys=True, separators=(",", ":")))
    return 0


def _interrupt(signum, _frame) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupt)
    signal.signal(signal.SIGHUP, _interrupt)
    sys.exit(main(sys.argv))
