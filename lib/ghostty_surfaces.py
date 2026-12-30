#!/usr/bin/env python3
"""Map Ghostty surfaces to their windows for one save.

Presenting a surface can change the selected tab or split, or move focus.

"map" is the lookup of an explicitly requested save and may do all of that.
Its map stays with that save because a tab can move between existing windows
while keeping its surface ID.

"auto" serves every save once ghosttyAutoFolders is on, so it must do none of
that. It asks only while the process has exactly as many shells as windows:
each window then holds one shell, and presenting a window's only shell changes
nothing inside it. misc:focus_on_activate is off for the questions, so Hyprland
reports the window as urgent and focus stays put. A window rule can override
that option, so the lookup stops as soon as the focused window changes. The
answers are cached. A window that closes with its shell only loses its entry;
anything new means every shell is asked about again, because a tab dragged to
another window keeps its ID. With tabs or splits open the counts differ, and
those windows get no directory.
"""

from __future__ import annotations

import fcntl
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

import safe_fs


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
CACHE_NAME = "ghostty-surfaces.json"
# Ghostty starts a shell a moment before Hyprland lists its window. A shell
# counted in between would look like a tab.
SETTLE = 2.0
# A window rule can defeat the lookup every time. Stop until something changes.
MAX_TRIES = 3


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


def live_surfaces(pid: int) -> dict[str, str]:
    """Each surface ID with the first descendant carrying it."""
    found: dict[str, str] = {}
    queue = deque([(pid, 0)])
    seen: set[str] = {str(pid)}
    while queue:
        current, depth = queue.popleft()
        for kid in _children(current) - seen:
            seen.add(kid)
            sid = surface_of(kid)
            if sid:
                found.setdefault(sid, kid)
            elif depth < 3:
                queue.append((kid, depth + 1))
    return found


def shell_age(pid: int | str) -> float | None:
    """Seconds since a process started, or None when /proc cannot say."""
    try:
        # Field 22, counted after the command name, which may hold spaces.
        start = int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return uptime - start / os.sysconf("SC_CLK_TCK")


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


def focus_on_activate() -> bool | None:
    try:
        option = json.loads(_command("hyprctl", "getoption", "misc:focus_on_activate", "-j") or "")
    except ValueError:
        return None
    value = option.get("bool", option.get("int")) if isinstance(option, dict) else None
    return None if value is None else bool(value)


def set_focus_on_activate(value: bool) -> bool:
    _command("hyprctl", "repl",
             f"hl.config({{misc={{focus_on_activate={str(value).lower()}}}}})")
    return focus_on_activate() is value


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

    def activations(self, timeout: float, ignore_focus: str | None = None,
                    urgent_only: bool = False) -> set[str]:
        kinds = {"urgent"} if urgent_only else {"activewindowv2", "urgent"}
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
                if kind not in kinds:
                    continue
                address = window_address(value.strip())
                if address and (kind == "urgent" or address != ignore_focus):
                    addresses.add(address)
            if len(addresses) > 1 or (addresses and urgent_only):
                break
        return addresses


def shared_process(clients: list[dict]) -> tuple[str, set[str], dict[str, str]] | None:
    """The bus name, windows, and shells of the Ghostty that answers on D-Bus."""
    ghostty = [client for client in clients if isinstance(client, dict)
               and client.get("mapped") and client.get("class") in GHOSTTY_CLASSES]
    if not ghostty or not (owner := bus_owner()):
        return None
    name, pid = owner
    windows = {address for client in ghostty if str(client.get("pid")) == str(pid)
               and (address := window_address(client.get("address")))}
    if not windows or not (surfaces := live_surfaces(pid)):
        return None
    return name, windows, surfaces


def map_surfaces(clients: list[dict]) -> dict[str, list[str]]:
    """Observe the windows for which Ghostty's probe produces an IPC event."""
    if not (shared := shared_process(clients)) or not (sock := event_socket()):
        return {}
    name, windows, surfaces = shared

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


def _ask_quietly(name: str, windows: set[str], surfaces: dict[str, str]) -> dict[str, str]:
    """{window: surface} for one shell per window, or {} unless every answer fits.

    The focused window is never marked urgent, so its shell stays silent. One
    silent shell is accepted, for the focused window, when it stays silent a
    second time.
    """
    if not (sock := event_socket()):
        return {}
    events = Events(sock)
    deadline = time.monotonic() + PROBE_TIMEOUT
    active = active_window()
    original = focus_on_activate()

    def ask(sid: str) -> set[str] | None:
        if time.monotonic() >= deadline or not events.drain() or not present(name, sid):
            return None
        observed = events.activations(ANSWER_TIMEOUT, urgent_only=True)
        # A focus_on_activate window rule beats the option. Do not go on moving
        # the focus from window to window.
        return observed if active_window() == active else None

    answers: dict[str, str] = {}
    silent: list[str] = []
    try:
        if original is None or (original and not set_focus_on_activate(False)):
            return {}
        for sid in sorted(surfaces):
            observed = ask(sid)
            if observed == set() and not silent:
                silent.append(sid)
                continue
            if not observed or len(observed) != 1 or not observed <= windows - {active, *answers}:
                return {}
            answers[observed.pop()] = sid
        if silent:
            if windows - set(answers) != {active} or ask(silent[0]) != set():
                return {}
            answers[active] = silent[0]
        return answers
    finally:
        if original:
            # A second signal must not leave the user's setting switched off.
            held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGHUP})
            try:
                if not set_focus_on_activate(True) and not set_focus_on_activate(True):
                    print("ghostty-surfaces: could not switch misc:focus_on_activate back on",
                          file=sys.stderr)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, held)
        sock.close()


def _load(dir_fd: int) -> tuple[dict[str, str], dict]:
    """The cached {window: surface}, and the failed tries for one desktop."""
    try:
        doc = json.loads(safe_fs.read_bytes(dir_fd, CACHE_NAME) or b"{}")
    except (ValueError, RecursionError):
        doc = {}
    windows = doc.get("windows") if isinstance(doc, dict) else None
    tries = doc.get("tries") if isinstance(doc, dict) else None
    cached = {address: sids[0] for address, sids in windows.items()
              if window_address(address) == address and isinstance(sids, list) and len(sids) == 1
              and isinstance(sids[0], str) and SURFACE_ID.fullmatch(sids[0])
              } if isinstance(windows, dict) else {}
    return cached, tries if isinstance(tries, dict) else {}


def _store(dir_fd: int, windows: dict[str, str], tries: dict | None = None) -> None:
    doc: dict = {"windows": {address: [sid] for address, sid in windows.items()}}
    if tries:
        doc["tries"] = tries
    safe_fs.write_bytes(dir_fd, CACHE_NAME,
                        (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode())


def _auto_map(dir_fd: int, name: str, windows: set[str], surfaces: dict[str, str]) -> dict[str, str]:
    cached, tries = _load(dir_fd)
    young = {sid for sid in surfaces.keys() - set(cached.values())
             if (age := shell_age(surfaces[sid])) is None or age < SETTLE}
    if young:
        # Its window may not be listed yet. Decide nothing until the next save.
        settled = surfaces.keys() - young == set(cached.values()) and cached.keys() <= windows
        return cached if settled else {}
    if len(surfaces) != len(windows):
        # A tab can be on its way to another window, so forget the old places.
        if cached or tries:
            _store(dir_fd, {})
        return {}
    if len(windows) == 1:
        return {}  # its only shell needs no map

    known = {address: sid for address, sid in cached.items()
             if address in windows and sid in surfaces}
    if known.keys() == windows and set(known.values()) == surfaces.keys():
        if known != cached:
            _store(dir_fd, known)
        return known

    desktop = sorted(windows) + sorted(surfaces)
    count = tries.get("count") if tries.get("set") == desktop else 0
    count = count if isinstance(count, int) else 0
    if count >= MAX_TRIES:
        return {}
    answers = _ask_quietly(name, windows, surfaces)
    _store(dir_fd, answers, None if answers else {"set": desktop, "count": count + 1})
    return answers


def auto_surfaces(clients: list[dict], state_dir: str) -> dict[str, list[str]]:
    """Map the shared process's windows without changing a tab, split, or focus."""
    if not (shared := shared_process(clients)):
        return {}
    dir_fd = safe_fs.open_dir_chain(state_dir, create=True)
    try:
        # Saves of two names can overlap. One must not read the option while
        # the other has it switched off.
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        return {address: [sid] for address, sid in _auto_map(dir_fd, *shared).items()}
    finally:
        os.close(dir_fd)


def main(argv: list[str]) -> int:
    auto = len(argv) == 3 and argv[1] == "auto"
    if argv[1:] != ["map"] and not auto:
        print("usage: ghostty_surfaces.py map | auto STATE_DIR  < clients.json", file=sys.stderr)
        return 2
    try:
        raw = sys.stdin.read(MAX_CLIENT_BYTES + 1)
        clients = json.loads(raw) if len(raw) <= MAX_CLIENT_BYTES else None
    except (ValueError, RecursionError):
        clients = None
    if not isinstance(clients, list):
        print("ghostty-surfaces: expected a JSON client list", file=sys.stderr)
        return 2
    try:
        mapping = auto_surfaces(clients, argv[2]) if auto else map_surfaces(clients)
    except (OSError, safe_fs.Refused, safe_fs.TooLarge) as exc:
        print(f"ghostty-surfaces: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(mapping, sort_keys=True, separators=(",", ":")))
    return 0


def _interrupt(signum, _frame) -> None:
    # systemd and `timeout` can both signal this process. A repeat must not
    # interrupt the cleanup that the first one started.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupt)
    signal.signal(signal.SIGHUP, _interrupt)
    sys.exit(main(sys.argv))
