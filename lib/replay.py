#!/usr/bin/env python3
"""Restore a hyprresume session through the Lua IPC of Hyprland 0.56+.

hyprresume writes a good session file and then cannot replay it: it drives the
compositor with the pre-Lua syntax (`keyword windowrule[...]`, `exec [workspace
N] ...`, `movetoworkspacesilent`), which a Lua-configured Hyprland rejects
without ever returning an error -- so it reports 6/6 restored against an empty
screen. This reads the same file and replays it with hl.dispatch(hl.dsp.*).

Three things this does that the naive version did not:

  1. Places each window by address AFTER it maps, instead of trusting the
     workspace that was focused at launch time. With single-instance apps
     (Chromium) the window is created by the pre-existing process, so the
     focused-workspace trick lands windows on arbitrary workspaces.
  2. Re-applies floating/geometry by address, with the right selector
     (hyprctl already reports the address with its 0x prefix).
  3. Adopts a window that is already on screen rather than counting it as a
     failure -- a restore may run when part of the session survived.

Proof-of-concept for the Omarchy session plugin, not the plugin itself.
"""

import difflib
import contextlib
import json
import shlex
import shutil
import signal
import stat
import re
import os
import subprocess
import sys
import time
import traceback
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_session import repair_sessions, session_window_count, write_atomic  # noqa: E402
import apps as apps_registry  # noqa: E402
import restore_log  # noqa: E402
from resolve import skip_env_wrapper  # noqa: E402
from safe_fs import read_capped_path  # noqa: E402
from groups import restore as restore_groups  # noqa: E402
from tiled_layout import restore_tiled  # noqa: E402

SESSION = Path.home() / ".local/share/omasession/sessions/last.toml"
OMARCHY_MENU_TERMINAL = "org.omarchy.terminal"


def _window_timeout() -> float:
    """Read windowTimeoutSec and use 15 seconds when it is missing or invalid."""
    raw = os.environ.get("OMASESSION_WINDOW_TIMEOUT", "")
    try:
        value = float(raw)
    except ValueError:
        return 15.0
    return value if 5.0 <= value <= 120.0 else 15.0


WINDOW_TIMEOUT = _window_timeout()
BROWSER_TIMEOUT = 40.0
BROWSER_QUIET = 10.0    # allow slower profiles to finish native session restore
BROWSER_START = 4.0     # longest wait for a cold browser before handing it more profiles
SETTLE = 0.4
# An app started cold may reopen its own saved windows (Zed with
# restore_on_startup = "last_session"). They map one by one, a moment apart:
# measured 2026-12-09 on Zed 1.31, the second one was not up 1.2 s after the
# first. Wait this long without a new window before deciding it reopened none.
OWN_RESTORE_QUIET = 3.0
OWN_RESTORE_TIMEOUT = 15.0

# Ordered restore. A layout that places windows by the order they arrive -- a
# Hyprland Lua layout (hl.layout.register), master -- cannot be rebuilt from
# saved rectangles the way restore_tiled rebuilds dwindle. What it needs is the
# right arrival order. So while restoring, every window is parked on a hidden
# special workspace instead of placed, and once all are open they move to their
# real workspaces one by one in saved slot order (the `order` field written by
# capture.py). On when the Lua config defines window_slot_order(), or with
# restoreOrder=true; off with restoreOrder=false.
STAGING_WORKSPACE = "special:omasession-restore"
_staged: list[tuple[str, dict, bool]] | None = None

# hl.dsp.window.fullscreen_state takes a mode, not a flag. Hyprland efb50993,
# src/managers/fullscreen/FullscreenController.hpp:12-15.
FS_NONE, FS_MAXIMIZED, FULLSCREEN = 0, 1, 2
POLL = 0.25

# Chromium-family browsers restore their own windows, tabs and history -- the
# one thing no amount of /proc reading can reconstruct, because the URLs were
# arguments to an invocation that already exited and every window shares a PID.
# Let the browser do it, then place what it opened.
#
# Two obstacles, and they differ per vendor:
#   * after a hard kill the profile is marked "Crashed", and a crashed profile
#     waits for a click on the "Restore pages?" bar -- even with
#     --restore-last-session. Affects every vendor.
#   * Chrome (not Chromium) shows its onboarding pages *instead of* restoring
#     on the first launch after each version milestone. --no-first-run does not
#     stop it; the policy documented in the README plus last_whats_new_version do.
#
# Keyed by the window class Hyprland reports.
# Terminals take their working directory as an argument; hyprresume records the
# cwd but never replays it. Keyed by the class Hyprland reports.
TERMINAL_CWD_FLAG = {
    "foot": "--working-directory",
    "Alacritty": "--working-directory",
    "kitty": "--directory",
    "com.mitchellh.ghostty": "--working-directory",
}

BROWSERS = {
    "chromium": {
        "profile": "~/.config/chromium/Default/Preferences",
        "binary": "chromium",
        "comm": "chromium",
        "policy_dir": "/etc/chromium/policies/managed",
    },
    "google-chrome": {
        "profile": "~/.config/google-chrome/Default/Preferences",
        "binary": "google-chrome-stable",
        # O processo se chama `chrome`, nao `google-chrome-stable`.
        "comm": "chrome",
        "policy_dir": "/etc/opt/chrome/policies/managed",
    },
    "brave-browser": {
        "profile": "~/.config/BraveSoftware/Brave-Browser/Default/Preferences",
        "binary": "brave",
        "comm": "brave",
        "policy_dir": "/etc/brave/policies/managed",
    },
    "vivaldi-stable": {
        "profile": "~/.config/vivaldi/Default/Preferences",
        "binary": "vivaldi-stable",
        "comm": "vivaldi-bin",
        "policy_dir": "/etc/vivaldi/policies/managed",
    },
    "helium": {
        # Helium (imput.net) is Chromium underneath: same Preferences, Local
        # State and SNSS session files, under its own reverse-DNS folder.
        "profile": "~/.config/net.imput.helium/Default/Preferences",
        "binary": "helium-browser",
        # /opt/helium-browser-bin/helium, started by the helium-browser wrapper.
        "comm": "helium",
        # Helium reads Chromium's policy path.
        "policy_dir": "/etc/chromium/policies/managed",
    },
}


# Session files whose window-by-window shutdown damage has been measured and
# undone (docs/plans/008; Helium's measurement is one real reboot, not the
# lab). Same SNSS format in the others, but unmeasured.
SESSION_REPAIR_BROWSERS = frozenset({"google-chrome", "chromium", "helium"})

HELIUM_ARCH_LAUNCHERS = {
    Path("/opt/helium/helium"),
    Path("/opt/helium/helium-wrapper"),
    Path("/opt/helium-browser-bin/helium"),
    # helium-browser-bin's /usr/bin/helium-browser links here.
    Path("/opt/helium-browser-bin/helium-wrapper"),
}
HELIUM_SYSTEM_FLAGS = Path("/etc/helium-browser-flags.conf")
HELIUM_FLAGS_MAX_BYTES = 64 * 1024
HELIUM_LITERAL_FLAG = re.compile(r"-{1,2}[a-zA-Z0-9][a-zA-Z0-9-]*(?:=[a-zA-Z0-9_./,:@%+=#-]*)?")


def profile_root(app: str) -> Path:
    """The browser's user data directory (the parent of every profile)."""
    return Path(BROWSERS[app]["profile"]).expanduser().parent.parent


def helium_selects_profile(args) -> bool:
    return any(arg.partition("=")[0].lstrip("-") in ("user-data-dir", "profile-directory")
               for arg in args)


def helium_flags_may_select_profile(path: Path) -> bool:
    """Return true for profile overrides or flags we cannot interpret safely."""
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(
                name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > HELIUM_FLAGS_MAX_BYTES:
                return True
            raw = file.read(HELIUM_FLAGS_MAX_BYTES + 1)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if len(raw) > HELIUM_FLAGS_MAX_BYTES:
        return True
    try:
        lines = raw.decode("utf-8").split("\n")
    except UnicodeError:
        return True
    # The Arch wrapper evaluates shell syntax. Only literal flags prove that
    # it will keep the default profile. A hash inside a value is literal.
    for line in lines:
        if not line.strip(" \t") or line.lstrip(" \t").startswith("#"):
            continue
        args = re.split(r"[ \t]+", line.strip(" \t"))
        if not all(HELIUM_LITERAL_FLAG.fullmatch(arg) for arg in args) or helium_selects_profile(args):
            return True
    return False


def helium_launch_environment() -> dict[str, str] | None:
    """A scoped UWSM app inherits the live compositor environment."""
    keys = ("HOME", "PATH", "UWSM_APP_UNIT_TYPE", "BASH_ENV", "XDG_CONFIG_HOME",
            "CHROME_CONFIG_HOME", "CHROME_USER_DATA_DIR", "HELIUM_USER_FLAGS")
    encoded_keys = ",".join(lua(key) for key in keys)
    script = f"""
        local rows = {{'OMASESSION_ENV'}}
        for _, key in ipairs({{{encoded_keys}}}) do
            local value = os.getenv(key)
            if value then
                local hex = value:gsub('.', function(c)
                    return string.format('%02x', string.byte(c))
                end)
                table.insert(rows, key .. '=' .. hex)
            end
        end
        return table.concat(rows, '\\n')
    """
    try:
        marker, *rows = hypr(script).splitlines()
        if marker != "OMASESSION_ENV":
            return None
        settings = {}
        for row in rows:
            key, value = row.split("=", 1)
            if key not in keys or key in settings:
                return None
            settings[key] = os.fsdecode(bytes.fromhex(value))
    except (OSError, ValueError):
        return None
    return settings if settings.get("UWSM_APP_UNIT_TYPE", "scope") == "scope" else None


def helium_profile_environment_is_default(settings: dict[str, str]) -> bool:
    default_home = Path.home()
    return (settings.get("HOME") == str(default_home)
            and Path(settings.get("XDG_CONFIG_HOME") or default_home / ".config") == default_home / ".config"
            and not any(settings.get(key) for key in ("BASH_ENV", "CHROME_CONFIG_HOME", "CHROME_USER_DATA_DIR"))
            and not helium_selects_profile(settings.get("HELIUM_USER_FLAGS", "").split()))


def helium_windows_use_default_profile(clients: list[dict]) -> bool:
    """Only read Local State when every captured Helium process uses its default."""
    pids = {int(client.get("pid") or 0) for client in clients if client.get("class") == "helium"}
    if not pids or 0 in pids:
        return False
    for pid in pids:
        process = Path(f"/proc/{pid}")
        try:
            if process.joinpath("exe").readlink() not in HELIUM_ARCH_LAUNCHERS:
                return False
            args = process.joinpath("cmdline").read_bytes().split(b"\0")
            settings = dict(os.fsdecode(item).split("=", 1)
                            for item in process.joinpath("environ").read_bytes().split(b"\0") if b"=" in item)
        except OSError:
            return False
        if not args[0] or helium_selects_profile(map(os.fsdecode, args[1:])):
            return False
        if not helium_profile_environment_is_default(settings):
            return False
    return True


def helium_uses_default_profile(command: str) -> bool:
    """Allow profile writes for a known launcher with no profile overrides."""
    launch_env = helium_launch_environment()
    if launch_env is None or not helium_profile_environment_is_default(launch_env):
        return False
    try:
        argv = shlex.split(command)
        launcher = shutil.which(argv[0], path=launch_env.get("PATH", os.defpath)) if argv else None
        if not launcher or Path(launcher).resolve() not in HELIUM_ARCH_LAUNCHERS:
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    if helium_selects_profile(argv[1:]):
        return False
    config = Path.home() / ".config"
    return (not helium_flags_may_select_profile(config / "helium-browser-flags.conf")
            and not helium_flags_may_select_profile(HELIUM_SYSTEM_FLAGS))


def last_active_profiles(app: str) -> list[str]:
    """Profiles the browser had open, from its Local State; [] if unknown.

    Chromium keeps this list current while it runs, so a save taken during the
    session names every profile with a window -- the set a restore has to
    reopen, not just Default.
    """
    try:
        state = json.loads((profile_root(app) / "Local State").read_text())
    except (OSError, ValueError):
        return []
    profile_state = state.get("profile") if isinstance(state, dict) else None
    profiles = profile_state.get("last_active_profiles") if isinstance(profile_state, dict) else None
    return [p for p in profiles if isinstance(p, str) and valid_profile(p)] if isinstance(profiles, list) else []


def valid_profile(name: str) -> bool:
    """A single folder name: no path separator, not empty, not `.` or `..`."""
    return bool(name) and "/" not in name and "\\" not in name and "\0" not in name \
        and name not in (".", "..")


def hypr(lua: str) -> str:
    """Run one Lua statement in the compositor."""
    try:
        out = subprocess.run(
            ["hyprctl", "repl", lua], capture_output=True, text=True, timeout=15
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    return (out.stdout + out.stderr).strip()


def lua(value) -> str:
    """Encode a Python value as a Lua literal.

    Every dispatcher argument reaches the compositor through this. The previous
    version interpolated straight into an f-string, which broke on the first
    directory containing a space and, worse, let a quote or a backslash close
    the Lua string early -- a rejection Hyprland does not report back, which is
    the exact failure mode this project exists to catch.

    Strings become decimal escapes, three digits per UTF-8 byte. That is
    unambiguous by construction: no quote, backslash, newline or `]]` inside the
    value can terminate the literal, so there is nothing left to get wrong.
    Long-bracket syntax (`[[...]]`) would not do -- it can be closed by a `]]`
    in the value, it swallows a leading newline, and it offers no protection at
    all on the shell side of exec_cmd.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return '"' + "".join(f"\\{b:03d}" for b in value.encode()) + '"'
    if isinstance(value, dict):
        return "{" + ",".join(f"[{lua(k)}]={lua(v)}" for k, v in value.items()) + "}"
    raise ValueError(f"cannot encode {value!r} as Lua")


def dispatch(method: str, *positional, **args) -> str:
    """hl.dispatch(hl.dsp.<method>(...)) with every argument encoded.

    Two calling conventions, and getting them backwards fails silently:
    `hl.dsp.exec_cmd` takes ONE positional string, while the window and focus
    dispatchers take a table. Passing a table to exec_cmd launches nothing and
    Hyprland reports no error -- which is how a refactor of this function
    disabled every relaunch here without a single failing line of output.
    """
    if positional:
        if args:
            raise ValueError("dispatcher takes positional or table args, not both")
        body = ",".join(lua(v) for v in positional)
    else:
        body = "{" + ",".join(f"{k}={lua(v)}" for k, v in args.items()) + "}"
    return hypr(f"hl.dispatch(hl.dsp.{method}({body}))")


def workspace_arg(workspace):
    """What hl.dsp.*.move accepts for a workspace.

    hyprresume records the workspace as a string ("3"), so the old
    `workspace={ws}` happened to emit a bare number and worked -- by accident.
    A named workspace would have emitted `workspace=my-notes`, which is a Lua
    syntax error, silently. Numbers stay numbers; anything else is a name, and
    special workspaces keep their `special:` prefix.
    """
    text = str(workspace)
    if text.lstrip("-").isdigit():
        return int(text)
    return text if text.startswith("special:") else f"name:{text}"


def clients() -> list[dict]:
    try:
        out = subprocess.run(
            ["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=15
        )
        return json.loads(out.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return []


def mapped() -> list[dict]:
    # Hyprland 0.57 leaves "id" out for a workspace without a number, such as
    # the special staging workspace; 0.56 gave those a negative id.
    return [c for c in clients()
            if c.get("mapped") and c.get("workspace", {}).get("id", 0) > 0]


def find_new(known: set[str], timeout: float, app: str | None = None):
    """First mapped window whose address is not in `known`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for c in mapped():
            if c["address"] not in known and (app is None or c.get("class") == app):
                return c
        time.sleep(POLL)
    return None


def place(addr: str, spec: dict) -> None:
    """Put an already-mapped window where the session file says it belongs."""
    if _staged is not None:
        stage(addr, spec, browser=False)
        return
    sel = f"address:{addr}"
    ws = spec.get("workspace")
    if ws is not None:
        dispatch("window.move", window=sel, workspace=workspace_arg(ws))
        time.sleep(SETTLE)

    # Recorded by hyprresume and, until now, thrown away -- while the README
    # promised geometry came back identical.
    #
    # The mode number is not a boolean. In Hyprland efb50993,
    # FullscreenController.hpp defines NONE=0, MAXIMIZED=1, FULLSCREEN=2, and
    # the Lua dispatcher passes the number straight through: the first version
    # of this line sent 1 and quietly maximized every window that had been
    # fullscreen. hyprresume records a boolean, so true means fullscreen.
    if spec.get("fullscreen"):
        dispatch("window.fullscreen_state", window=sel,
                 internal=FULLSCREEN, client=FULLSCREEN)
        time.sleep(SETTLE)

    if not spec.get("floating"):
        return

    dispatch("window.float", window=sel, action="on")
    time.sleep(SETTLE)
    size = spec.get("size") or [None, None]
    pos = spec.get("position") or [None, None]
    if size[0] and size[1]:
        dispatch("window.resize", window=sel, x=size[0], y=size[1], exact=True)
        time.sleep(SETTLE)
    if pos[0] is not None and pos[1] is not None:
        # exact=true here too: probe.sh sets positions with it and resize above
        # already used it, so without it the saved coordinates were being
        # applied under a different meaning than the one they were measured in.
        dispatch("window.move", window=sel, x=pos[0], y=pos[1], exact=True)
        time.sleep(SETTLE)


def stage(addr: str, spec: dict, browser: bool) -> None:
    """Park a restored window until place_staged() puts it in its slot."""
    dispatch("window.move", window=f"address:{addr}",
             workspace=STAGING_WORKSPACE, follow=False)
    time.sleep(SETTLE)
    _staged.append((addr, spec, browser))


def slot_order(spec: dict) -> int:
    """Saved position among the windows of its workspace; unknown goes last."""
    order = spec.get("order", spec.get("_spec", {}).get("order"))
    return order if isinstance(order, int) else 1 << 30


def place_staged() -> None:
    """Move every parked window to its workspace, in saved slot order.

    The sort is stable, so windows without an `order` (an older session file)
    keep the order they were restored in.

    SIGTERM, SIGHUP and SIGINT are caught, not blocked, while this runs: a
    blocked mask would be inherited by every hyprctl child, and a stop request
    would wait for the whole ordered pass. A signal here ends the ordered pass
    early instead; release_parked() in the finally still puts every window on
    its workspace, and the signal is acted on after that.
    """
    global _staged, _deferred_signal
    staged, _staged = _staged or [], None
    stop = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    previous = {sig: signal.signal(sig, defer_signal) for sig in stop}
    try:
        for addr, spec, browser in sorted(staged, key=lambda item: slot_order(item[1])):
            if _deferred_signal is not None:
                break
            # One failed move must not leave the rest parked.
            try:
                if browser:
                    move_to(addr, spec["workspace"])
                else:
                    place(addr, spec)
            except Exception as exc:
                print(f"  ! could not place {addr}: {exc}")
    finally:
        try:
            release_parked({addr: spec.get("workspace") for addr, spec, _ in staged})
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            signum, _deferred_signal = _deferred_signal, None
            if signum == signal.SIGINT:
                raise KeyboardInterrupt
            if signum is not None:
                raise SystemExit(128 + signum)


_deferred_signal: int | None = None


def defer_signal(signum, _frame) -> None:
    """Note a stop request during placement; place_staged() acts on it."""
    global _deferred_signal
    if _deferred_signal is None:
        _deferred_signal = signum


def layout_reports_order() -> bool:
    """Whether the Lua config defines window_slot_order().

    Only a layout that slots windows by arrival order gains from ordered
    restore, and such a config is the one that defines the hook. Dwindle and
    master users would only see their windows hidden while restore runs.
    """
    try:
        out = subprocess.run(
            ["hyprctl", "repl",
             'return type(window_slot_order) == "function" and "yes" or "no"'],
            capture_output=True, text=True, timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return out.stdout.strip() == "yes"


def restore_order_enabled(setting: str) -> bool:
    """restoreOrder: true forces ordered restore, false turns it off, and auto
    (the default) uses it only when the config reports a slot order."""
    if setting == "true":
        return True
    if setting == "false":
        return False
    return layout_reports_order()


def release_parked(targets: dict[str, object] | None = None) -> int:
    """Move anything still on the staging workspace to where it belongs.

    A move the compositor dropped, or a restore killed mid-way, would otherwise
    leave windows hidden there -- and the next save would not see them. A window
    with no known target goes to the active workspace. Returns how many moved.
    """
    targets = targets or {}
    moved = 0
    parked = [c for c in clients()
              if c.get("workspace", {}).get("name") == STAGING_WORKSPACE]
    if not parked:
        return 0
    try:
        active = json.loads(subprocess.run(
            ["hyprctl", "activeworkspace", "-j"], capture_output=True,
            text=True, timeout=15).stdout)["id"]
    except (subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError):
        active = 1
    for c in parked:
        ws = targets.get(c["address"])
        try:
            move_to(c["address"], ws if ws is not None else active)
        except Exception as exc:
            print(f"  ! could not release {c['address']}: {exc}")
            continue
        moved += 1
    return moved


def wait_for_own_restore(app: str, known: set[str], want: int) -> list[dict]:
    """Windows of `app` the app opened by itself right after a cold start.

    Returns once `want` new windows are up, or once none has appeared for
    OWN_RESTORE_QUIET seconds -- an app that restores nothing costs that wait
    once, at its first launch.
    """
    deadline = time.monotonic() + OWN_RESTORE_TIMEOUT
    found: dict[str, dict] = {}
    last_change = time.monotonic()
    while time.monotonic() < deadline:
        current = {c["address"]: c for c in mapped()
                   if c["address"] not in known and c.get("class") == app}
        if current.keys() != found.keys():
            last_change = time.monotonic()
        found = current
        if len(found) >= want or time.monotonic() - last_change >= OWN_RESTORE_QUIET:
            break
        time.sleep(POLL)
    return list(found.values())


def later_launches(specs: list[dict], index: int) -> list[dict]:
    """Specs after `index` (1-based) of the same app that will need a launch.

    A spec already reserved for a window on screen adopts it; the rest would
    each start the app again.
    """
    app = specs[index - 1].get("app_id")
    return [s for s in specs[index:]
            if s.get("app_id") == app and s.get("_adopt_address") is None]


def restore(spec: dict, claimed: set[str], index: int, total: int,
            siblings: list[dict] | None = None) -> bool:
    """Bring back one saved window: adopt one on screen, or launch the app.

    `siblings` are the later saved windows of the same app that would each
    need a launch. When this launch starts the app cold, the app may reopen
    them itself; those windows are handed to the siblings to adopt instead of
    launching the app again, which would add an empty window (measured on Zed:
    a second `zed` opened "empty project" next to the two it had restored).
    """
    app = spec.get("app_id", "?")
    cmd = spec.get("launch_cmd")
    ws = spec.get("workspace", "1")

    # 3. Adopt a surviving window of the same class before launching another.
    for c in mapped():
        if (c["address"] not in claimed and c.get("class") == app
                and ("_adopt_address" not in spec or spec["_adopt_address"] == c["address"])):
            claimed.add(c["address"])
            spec["_restored_address"] = c["address"]
            place(c["address"], spec)
            print(f"[{index}/{total}] {app}: adopted existing window → ws{ws}")
            return True

    if not cmd:
        print(f"[{index}/{total}] {app}: no launch_cmd, skipped")
        return False

    # A terminal's cwd is recorded but never replayed by hyprresume; foot takes
    # it as an argument, so put it back on the command line.
    # Two layers, and the Lua encoder only covers one of them: exec_cmd hands
    # the string to `sh -c`, so a directory containing `;` or `$(...)` runs
    # regardless of how the Lua literal was written. shlex.quote is what makes
    # the shell side safe -- and it is also what makes a plain space work, which
    # is the failure anyone hits first with a folder named "my project".
    #
    # The option goes BEFORE any `--`: hyprresume records terminals as
    # `foot -- btop`, and appending after the separator hands the flag to btop.
    cwd = spec.get("cwd")
    detail = ""
    if app in TERMINAL_CWD_FLAG:
        # What the log needs to tell a bad save from a bad restore: the cwd
        # the save recorded, whether it still exists, and whether a program
        # was saved to run inside the terminal.
        where = f"cwd {cwd}" if cwd else "no cwd saved"
        if cwd and not os.path.isdir(cwd):
            where += " (gone)"
        program = cmd.partition(" -- ")[2].split(" ", 1)[0]
        detail = f"  ({where}; {'runs ' + program if program else 'no program saved'})"
    if cwd and app in TERMINAL_CWD_FLAG and TERMINAL_CWD_FLAG[app] not in cmd:
        flag = f"{TERMINAL_CWD_FLAG[app]}={shlex.quote(cwd)}"
        head, sep, tail = cmd.partition(" -- ")
        cmd = f"{head} {flag}{sep}{tail}"

    on_screen = mapped()
    known = {c["address"] for c in on_screen} | claimed
    cold = not any(c.get("class") == app for c in on_screen)
    launch_command = f"uwsm app -- {cmd}"
    dispatch("exec_cmd", launch_command)

    win = find_new(known, WINDOW_TIMEOUT, app)
    if win is not None and cold and siblings:
        opened = wait_for_own_restore(app, known, 1 + len(siblings))
        if not opened:
            print(f"  ! {app}: startup window disappeared before placement")
            return False
        reserve_existing([spec, *siblings], opened)
        adopted = sum(s["_adopt_address"] is not None for s in siblings)
        if adopted:
            print(f"[{index}/{total}] {app}: reopened {adopted} more saved "
                  f"window(s) itself; adopting them instead of launching again")
        address = spec["_adopt_address"]
        win = next((c for c in opened if c["address"] == address), None)
        if win is None:
            # Every observed window matched a later spec. Keep those matches
            # and request a new window for the current spec.
            known.update(c["address"] for c in mapped())
            dispatch("exec_cmd", launch_command)
            win = find_new(known, WINDOW_TIMEOUT, app)

    if win is None:
        print(f"[{index}/{total}] {app}: no window after {WINDOW_TIMEOUT:.0f}s{detail}")
        return False

    claimed.add(win["address"])
    spec["_restored_address"] = win["address"]
    place(win["address"], spec)
    print(f"[{index}/{total}] {app}: restored → ws{ws}{detail}")
    resumed = re.search(r"claude --resume ([0-9a-f]{8})-", cmd)
    if resumed:
        print(f"    resumes the claude conversation {resumed.group(1)}…")
    return True


def is_blank_tab(title: str) -> bool:
    """A browser's own placeholder window, not anything that was ever saved.

    Measured on a real reboot: Chromium sometimes opens this window before its
    session-restore windows have appeared, as a distinct, separately-timed
    window rather than a tab inside one of them. No saved page is ever titled
    exactly this, so matching on it here cannot mistake real content for noise.
    """
    return strip_suffix(title) == "New Tab"


def wait_for_browser(app: str, known: set[str], want: int) -> list[dict]:
    """Windows of `app` that appeared, waiting only as long as it takes.

    Returns as soon as `want` *real* windows are up, or once the count has
    stopped changing for BROWSER_QUIET seconds -- the browser reopens its
    windows in a burst, so a quiet gap means it is done, however many it
    managed. A blank placeholder window does not count toward `want`: measured
    2026-09-10, it can appear before the actual saved windows do, and counting
    it let this return before a real, still-loading window ever showed up --
    that window then appeared after this function had already moved on,
    unclaimed and unplaced, while the blank window went on to steal its slot
    below.
    """
    deadline = time.monotonic() + BROWSER_TIMEOUT
    found: list[dict] = []
    signature: tuple[str, ...] = ()
    last_change = time.monotonic()
    while time.monotonic() < deadline:
        current = [c for c in mapped()
                   if c["address"] not in known and c.get("class") == app]
        current_signature = tuple(sorted(c["address"] for c in current))
        if current_signature != signature:
            signature = current_signature
            last_change = time.monotonic()
        found = current
        real = [w for w in found if not is_blank_tab(w.get("title", ""))]
        if len(real) >= want:
            return found
        if found and time.monotonic() - last_change >= BROWSER_QUIET:
            return found
        time.sleep(POLL)
    return found


def strip_suffix(title: str) -> str:
    """Drop the vendor suffix browsers append: 'Foo - Google Chrome' → 'Foo'."""
    for suffix in (" - Google Chrome", " - Chromium", " - Brave", " - Vivaldi",
                   " - Helium"):
        if title.endswith(suffix):
            return title[: -len(suffix)]
    return title


def normalize(title: str) -> str:
    """Suffix-stripped, lowercased, alphanumerics only."""
    return re.sub(r"[^a-z0-9]", "", strip_suffix(title).lower())


def move_to(addr: str, workspace) -> None:
    dispatch("window.move", window=f"address:{addr}",
             workspace=workspace_arg(workspace))
    time.sleep(SETTLE)


def take_best_match(title: str, candidates: list[dict]) -> dict | None:
    """Pop the saved window whose title best matches, or None if none is close.

    An exact hit wins outright. Otherwise compare the vendor suffix-stripped
    titles: a page caught mid-load reports its domain, so 'wiki.hypr.land' has
    to still find 'Hyprland Wiki'. 0.6 is permissive enough for that and tight
    enough not to swap two unrelated pages.
    """
    if not candidates:
        return None
    for i, cand in enumerate(candidates):
        if cand.get("title") == title:
            return candidates.pop(i)

    # Compare with punctuation and spacing removed, so a bare domain still
    # reaches its page title: "wiki.hypr.land" and "Hyprland Wiki" become
    # "wikihyprland" and "hyprlandwiki", which share the block "hyprland".
    bare = normalize(title)
    best_i, best_score = None, 0.0
    for i, cand in enumerate(candidates):
        other = normalize(cand.get("title", ""))
        if not bare or not other:
            continue
        score = difflib.SequenceMatcher(None, bare, other).ratio()
        if bare in other or other in bare:
            score = max(score, 0.8)
        if score > best_score:
            best_i, best_score = i, score
    if best_i is not None and best_score >= 0.6:
        return candidates.pop(best_i)
    return None


def plan_browser_matches(windows: list[dict], candidates: list[dict]):
    """Reserve every exact title before using approximate matches.

    Browser windows share one class, PID and command line, so title is the
    only useful key. Approximate matching is useful while a page is loading,
    but it must not consume a title that another window matches exactly.
    """
    available = list(candidates)
    exact: dict[int, dict] = {}
    used: set[int] = set()
    for win_i, window in enumerate(windows):
        title = window.get("title", "")
        for cand_i, candidate in enumerate(available):
            if cand_i not in used and candidate.get("title") == title:
                exact[win_i] = candidate
                used.add(cand_i)
                break

    remaining = [candidate for i, candidate in enumerate(available)
                 if i not in used]
    matches = dict(exact)
    for win_i, window in enumerate(windows):
        if win_i in matches:
            continue
        target = take_best_match(window.get("title", ""), remaining)
        if target is not None:
            matches[win_i] = target
    return matches, remaining


def reserve_existing(specs: list[dict], live: list[dict]) -> None:
    """Reserve exact titles before class-only adoption can consume them.

    Addresses bind the split tree to content, not compositor enumeration order.
    Repeated/changed terminal titles remain inherently ambiguous; use stable
    class-order fallback after reserving all the exact matches we can prove.
    """
    available = list(live)
    for spec in specs:
        spec["_adopt_address"] = None
        spec.pop("_restored_address", None)
        for index, window in enumerate(available):
            if (spec.get("title") and window.get("class") == spec.get("app_id")
                    and window.get("title") == spec["title"]):
                spec["_adopt_address"] = available.pop(index)["address"]
                break
    for spec in specs:
        if spec["_adopt_address"] is not None:
            continue
        for index, window in enumerate(available):
            if window.get("class") == spec.get("app_id"):
                spec["_adopt_address"] = available.pop(index)["address"]
                break


def browser_targets(app: str, specs: list[dict], titles: list[dict]) -> list[dict]:
    """Keep upstream's title matching while linking each slot to its geometry.

    Legacy snapshots have titles only in a sidecar; capture order breaks ties
    within a workspace. An inconsistent sidecar may still place browser windows
    as before, but cannot authorize reconstructing a layout from another slot.
    """
    remaining = list(specs)
    targets = []
    for title in titles:
        if title.get("class") != app:
            continue
        target = dict(title)
        for index, spec in enumerate(remaining):
            if (str(spec.get("workspace")) == str(title.get("workspace")) and
                    ("title" not in spec or spec["title"] == title.get("title"))):
                target["_spec"] = remaining.pop(index)
                break
        targets.append(target)
    return targets


def place_browser(addr: str, target: dict) -> None:
    if _staged is not None:
        stage(addr, target, browser=True)
    else:
        move_to(addr, target["workspace"])
    if "_spec" in target:
        target["_spec"]["_restored_address"] = addr


def browser_major_version(binary: str) -> int | None:
    """Major version of the installed browser, for the What's New milestone."""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True,
                             text=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    # A browser with its own version scheme names the Chromium it is built on,
    # and that milestone is the one What's New counts: "Helium 0.22.7.1
    # (Chromium 158.0.8127.107)" is 158, not 0.
    match = (re.search(r"Chromium (\d+)\.\d+", out)
             or re.search(r"(\d+)\.\d+", out))
    return int(match.group(1)) if match else None


def profile_ids(folder: Path) -> set[tuple[int, int]]:
    """Device and inode of a profile and of the parts the restore rewrites."""
    ids = set()
    for path in (folder, folder / "Preferences", folder / "Sessions"):
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        ids.add((info.st_dev, info.st_ino))
    return ids


def browser_shares_profile(args: list[bytes], ours: set[tuple[int, int]]) -> bool:
    """Does the browser started with `args` hold the profile `ours` names?

    Compared by device and inode, never as text: a link, a bind mount or `..`
    gives the same folder another spelling. Anything that leaves its data
    directory unknown counts as yes. OSError when it cannot be examined.
    """
    if b"--" in args:
        args = args[:args.index(b"--")]
    named = [value for flag, eq, value in (arg.partition(b"=") for arg in args[1:])
             if eq and flag in (b"--user-data-dir", b"-user-data-dir")]
    # No flag: its default directory. A relative path: its directory at launch
    # is not known any more.
    if len(named) != 1 or not named[0].startswith(b"/"):
        return True
    return any(profile_ids(entry) & ours for entry in Path(os.fsdecode(named[0])).iterdir())


def profile_in_use(prefs: Path, comm_name: str) -> bool:
    """Is a browser running against the profile we are about to rewrite?

    A live Chromium holds its preferences in memory and writes them out on exit,
    so editing the file underneath it is either lost or interleaved -- and the
    file we would be clobbering is the one every restore depends on. When that
    cannot be told, the answer is yes: a skipped repair costs some windows, a
    wrong one costs the profile.

    Matched on /proc/<pid>/comm, never on the command line. The first version of
    this matched the string anywhere in argv and reported "chromium is running"
    against a stopped browser, because the argv it matched was its own: the
    exact shape of the `pkill -f` mistake this project documents in plan 001.
    """
    try:
        ours = profile_ids(prefs.parent)
    except OSError:
        return True
    if not ours:
        return True
    me = os.getpid()
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if int(proc.name) == me or proc.stat().st_uid != os.getuid():
                continue
            if proc.joinpath("comm").read_text().strip() != comm_name:
                continue
            args = proc.joinpath("cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended while we looked
        except OSError:
            return True
        # A renderer or helper: the browser process it belongs to is listed
        # too. Chromium rewrites these titles with spaces in place of the NULs.
        if b" --type=" in args[0] or any(arg.startswith(b"--type=") for arg in args[1:]):
            continue
        try:
            if browser_shares_profile(args, ours):
                return True
        except OSError:
            return True
    return False


def linked_profile(folder: Path) -> bool:
    """A profile the restore neither reads nor writes: part of it is a link."""
    return any(p.is_symlink() for p in (folder, folder / "Preferences", folder / "Sessions"))


@contextlib.contextmanager
def pinned_dir(path: Path):
    """Hold `path` open while it is rewritten; OSError if it is a link.

    A linked profile or Sessions folder can point into another profile. The
    path handed back names the open directory itself, so swapping the name
    for a link afterwards changes nothing. Only the last component is
    checked: the browser's own directory may live elsewhere through a link.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


def arm_browser_profile(app: str, profile: str = "Default") -> bool:
    """Make the profile restore its own session on the next launch.

    This is the single most important write in the whole restore, and it took a
    measurement to learn that. With `exit_type` left as the teardown wrote it,
    the same snapshot reopens 0 of 3 tabs; with it set to "Normal", 3 of 3 --
    and `--restore-last-session` does NOT substitute for it (measured
    2026-09-09: 0/3 with the flag alone on a Crashed profile, 3/3 with the flag
    plus this write). See docs/plans/001-RESULTADO.md.

    Because everything depends on it, it is also the most dangerous write: a
    truncated Preferences makes Chromium rebuild the profile from scratch --
    bookmarks, extensions, all of it. Hence tempfile + os.replace, and a
    refusal when the browser is running.
    """
    spec = BROWSERS[app]
    # The name comes from the session file or Local State: one plain folder
    # name inside the browser's directory, or nothing gets written.
    if not valid_profile(profile):
        print(f"  ! ignoring browser profile {profile!r}: not a profile folder name")
        return False
    folder = profile_root(app) / profile
    prefs = folder / "Preferences"
    if linked_profile(folder):
        print(f"  ! {app} profile {profile!r} goes through a link; leaving it alone")
        return False
    if not prefs.is_file():
        return False

    # Asked before the check, not after: it runs the browser and can take
    # seconds, and nothing slow may sit between the check and the write.
    # Re-read every time: the browser updates itself, and a stale value brings
    # the promo tab back.
    major = browser_major_version(spec["binary"])
    if profile_in_use(prefs, spec.get("comm", spec["binary"])):
        print(f"  ! {app} is running, or that could not be ruled out; not touching "
              f"its Preferences. Close it first or its tabs will not come back.")
        return False

    policy = Path(spec["policy_dir"]) / "omasession-no-promo.json"
    if app == "google-chrome" and not policy.is_file():
        # "run browser-setup once, as root" foi a instrução até a rodada 20 --
        # o comando hoje recusa (issue #6243, HANCORE-linux: root não pode
        # mais carregar código deste checkout). A instrução certa agora é o
        # `sudo install -D -T -m 644 ...` literal do README, não um comando.
        print(f"  ! {policy} missing -- Chrome may show onboarding instead of "
              f"restoring (see the README's browser policy section for the "
              f"one-time manual command)")

    try:
        with pinned_dir(folder) as held:
            prefs = held / "Preferences"
            if prefs.is_symlink():
                return False
            data = json.loads(prefs.read_text())
            # `restore_on_startup` is deliberately NOT written: DESIGN.md §5 records
            # it as ignored, and writing into a preference the browser tracks buys
            # nothing while enlarging the blast radius of this write. The policy
            # file carries it. What we do write is what the measurement showed
            # actually decides the outcome.
            data.setdefault("profile", {})["exit_type"] = "Normal"
            data["profile"]["exited_cleanly"] = True
            # Mark the current milestone as seen.
            if major is not None:
                data.setdefault("browser", {})["last_whats_new_version"] = major

            # Atomic: a crash mid-write used to leave a truncated Preferences
            # behind, and this code runs at login on a machine whose GPU lockups
            # are why the snapshot interval is short.
            write_atomic(prefs, json.dumps(data).encode())
            return True
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  ! could not arm {app} profile: {exc}")
        return False


def repair_browser_session(app: str, want: int,
                           profiles: list[str] | tuple[str, ...] = ("Default",)) -> None:
    """Undo the window closes a window-by-window shutdown left in the session.

    Omarchy's menu reboot closes windows one at a time and Chromium drops each
    from its session but the last, so only one window comes back. Measured and
    proven in the lab, see docs/plans/008 and lib/browser_session.py. Runs only
    after arm_browser_profile, which refuses while the browser is running.
    Never fails the restore: at worst the session is left as the browser wrote it.

    Each profile keeps its own session, so each is repaired. The save cannot
    tell which profile a window was in -- they share a class -- so `want` is
    shared: a profile may reopen only what the other profiles' sessions leave
    of it, and all of them together never reopen more than the save had.
    """
    if app not in SESSION_REPAIR_BROWSERS:
        return
    spec = BROWSERS[app]
    root = profile_root(app)
    state_dir = Path(os.environ.get("XDG_STATE_HOME",
                                    str(Path.home() / ".local/state"))) / "omasession"
    backups = state_dir / "browser-sessions" / app
    counts = {p: 0 if linked_profile(root / p) else session_window_count(root / p / "Sessions")
              for p in profiles}
    for profile in profiles:
        label = f"{app} session" if len(profiles) == 1 else f"{app} {profile} session"
        # arm_browser_profile already refused a running browser; checked again
        # here because rewriting a session file under a live browser corrupts it.
        if profile_in_use(root / profile / "Preferences", spec.get("comm", spec["binary"])):
            print(f"  {label}: left as is: the browser is running, or that could not be ruled out")
            continue
        room = want - sum(n for p, n in counts.items() if p != profile)
        folder = root / profile
        if linked_profile(folder):
            print(f"  {label}: left as is: the folder goes through a link")
            continue
        if not (folder / "Sessions").is_dir():
            print(f"  {label}: no session file")
            continue
        # Anything at all goes to the log: a bug here must not cost the user
        # the rest of the restore.
        try:
            with pinned_dir(folder) as held, pinned_dir(held / "Sessions") as sessions:
                note = repair_sessions(sessions,
                                       backups if profile == "Default" else backups / profile,
                                       room)
                counts[profile] = session_window_count(sessions)
        except Exception as exc:
            note = f"left as is: {type(exc).__name__}: {exc}"
        print(f"  {label}: {note}")


def browser_command(command: str, *, restore_session: bool = True,
                    new_window: bool = False, profile: str | None = None) -> str:
    """Build a browser command without duplicating mutually exclusive flags."""
    argv = shlex.split(command)
    effective = skip_env_wrapper(argv)
    if not effective:
        return command
    prefix = argv[:len(argv) - len(effective)]
    boundary = next((i for i, arg in enumerate(effective) if arg == "--"), len(effective))
    head, tail = effective[:boundary], effective[boundary:]
    head = [arg for arg in head if arg != "--new-window"]
    if profile is not None:
        head = [arg for arg in head if not arg.startswith("--profile-directory")]
        head.append(f"--profile-directory={profile}")
    for flag in ("--restore-last-session", "--no-first-run", "--no-default-browser-check"):
        head = [arg for arg in head if arg != flag]
    if restore_session:
        head.append("--restore-last-session")
    head.extend(("--no-first-run", "--no-default-browser-check"))
    if new_window:
        head.append("--new-window")
    return shlex.join(prefix + head + tail)


def wait_for_existing_browser(app: str) -> list[dict]:
    """Wait for an already-running browser to stop adding windows."""
    deadline = time.monotonic() + BROWSER_TIMEOUT
    found: list[dict] = []
    signature: tuple[str, ...] = ()
    last_change = time.monotonic()
    while time.monotonic() < deadline:
        current = [c for c in mapped() if c.get("class") == app]
        current_signature = tuple(sorted(c["address"] for c in current))
        found = current
        if current_signature != signature:
            signature = current_signature
            last_change = time.monotonic()
        if found and time.monotonic() - last_change >= BROWSER_QUIET:
            return found
        time.sleep(POLL)
    return found


def restore_browser(app: str, specs: list[dict], titles: list[dict],
                    claimed: set[str]) -> int:
    """Request native browser restore, then place the windows it provides."""
    want = len(specs)
    default_command = BROWSERS["helium"]["binary"] if app == "helium" else app
    raw_cmd = specs[0].get("launch_cmd") or default_command
    existing = [c for c in mapped()
                if c.get("class") == app and c["address"] not in claimed]
    if existing:
        print(f"[browser] {app}: already running; preserving its current windows")
        found = wait_for_existing_browser(app)
        preserve_browser_windows = True
    else:
        armed = []
        if app != "helium" or helium_uses_default_profile(raw_cmd):
            # A plain launch restores only the last-used profile. The save
            # records every active profile; Local State is the fallback.
            saved = specs[0].get("browser_profiles")
            profiles = ([p for p in saved.split(",") if valid_profile(p)] if isinstance(saved, str)
                        else last_active_profiles(app)) or ["Default"]
            print(f"[browser] {app}: {want} window(s) in {len(profiles)} profile(s) "
                  f"-- requesting their saved sessions")
            root = profile_root(app)
            for profile in profiles:
                # Not even for the log: a link can lead to a pipe that never answers.
                if linked_profile(root / profile):
                    continue
                for line in restore_log.profile_lines(root / profile / "Preferences",
                                                      root / profile / "Sessions",
                                                      session_window_count):
                    print(f"  {profile}: {line}")
            armed = [p for p in profiles if arm_browser_profile(app, p)]
        if not armed and app != "helium":
            print(f"  ! no profile for {app}, falling back to per-window launch")
            return sum(restore(s, claimed, i, want) for i, s in enumerate(specs, 1))
        if armed:
            repair_browser_session(app, want, armed)
        known = {c["address"] for c in mapped()} | claimed
        preserve_browser_windows = not armed
        if preserve_browser_windows:
            print(f"[browser] {app}: profile unavailable for repair, requesting one native restore")
            cmd = browser_command(raw_cmd)
            dispatch("exec_cmd", f"uwsm app -- {cmd}")
        for i, profile in enumerate(armed):
            # The first launch starts the browser; the rest are handed to it,
            # which only works once it listens. Its first window says it does,
            # so a single profile never waits here.
            if i == 1:
                find_new(known, BROWSER_START, app)
            cmd = browser_command(raw_cmd, profile=profile)
            dispatch("exec_cmd", f"uwsm app -- {cmd}")

        # Wait for the browser to reopen what it intends to -- but stop as soon
        # as it settles. A fixed wait burns the whole timeout whenever the
        # browser hands back fewer windows than we saved.
        found = wait_for_browser(app, known, want)
    if not found:
        print(f"  ! {app} reopened nothing")

    # Title is the only key that survives -- the windows share a PID, a class
    # and a command line. But it is a soft key: a page that had not finished
    # loading reports its bare domain ("wiki.hypr.land") where the save
    # recorded the real title ("Hyprland Wiki"). Exact matching alone drops
    # those, so fall back to closest-match, then to leftover slots.
    wanted = browser_targets(app, specs, titles)
    matches, wanted = plan_browser_matches(found, wanted)
    placed = 0
    leftovers: list[dict] = []

    for index, win in enumerate(found):
        claimed.add(win["address"])
        target = matches.get(index)
        if target is None:
            leftovers.append(win)
            continue
        place_browser(win["address"], target)
        print(f"  → {strip_suffix(win['title'])[:40]:42s} ws{target['workspace']}")
        placed += 1

    # The browser reopens what *it* considers the last session, which need not
    # be the session we saved: it can hand back more windows than we asked for
    # (stale profile state) or fewer. Park the extras on the workspaces we
    # still expected to fill, so nothing piles up on the active one.
    #
    # A blank placeholder window is never one of those legitimate extras -- it
    # holds no content, saved or not, so filling a slot with it would silently
    # swap a real (just slower to appear) page for an empty one. Leave it
    # alone: a title alone is not enough evidence that the window has no
    # background tabs, and closing it could destroy recovered browser state.
    for win in leftovers:
        if is_blank_tab(win.get("title", "")):
            if preserve_browser_windows:
                print(f"  ! leaving unmatched blank browser window "
                      f"{strip_suffix(win.get('title', ''))[:40]}")
            elif wanted:
                target = wanted.pop(0)
                place_browser(win["address"], target)
                print(f"  ~ moving unmatched blank browser window "
                      f"to ws{target['workspace']}")
                placed += 1
            else:
                print(f"  ! extra blank browser window: "
                      f"{strip_suffix(win.get('title', ''))[:40]}")
            continue
        if preserve_browser_windows:
            print(f"  ! leaving unmatched live browser window "
                  f"{strip_suffix(win.get('title', ''))[:40]}")
            continue
        if wanted:
            target = wanted.pop(0)
            place_browser(win["address"], target)
            print(f"  ~ {strip_suffix(win['title'])[:40]:42s} ws{target['workspace']}"
                  f"  (no title match, filled a saved slot)")
            placed += 1
        else:
            print(f"  ! extra window the browser reopened: "
                  f"{strip_suffix(win.get('title', ''))[:40]}")

    # Whatever the browser did not hand back, open ourselves. The tabs of those
    # windows are gone -- only the browser could have restored them, and it
    # did not -- but an empty window on the right workspace preserves the shape
    # of the session, which is what the user navigates by. Leaving a hole would
    # silently shrink the desktop every time a browser exits uncleanly.
    for target in list(wanted) if not preserve_browser_windows else []:
        known_now = {c["address"] for c in mapped()} | claimed
        replacement = browser_command(raw_cmd, restore_session=False, new_window=True)
        dispatch("exec_cmd", f"uwsm app -- {replacement}")
        win = find_new(known_now, WINDOW_TIMEOUT, app)
        if win is None:
            print(f"  ! could not open a replacement window for "
                  f"ws{target['workspace']}")
            continue
        claimed.add(win["address"])
        place_browser(win["address"], target)
        wanted.remove(target)
        print(f"  + empty window → ws{target['workspace']}"
              f"  (browser did not restore \"{strip_suffix(target.get('title',''))[:28]}\")")
        placed += 1

    print(f"[browser] {app}: {placed}/{want} placed "
          f"({len(found)} reopened by the browser)")
    return min(placed, want)


def sidecar_for(toml: Path) -> Path:
    """`last.toml` -> `last.titles.json`.

    Built by stripping the suffix rather than with with_suffix(): a session
    named `work.v2.toml` used to become `work.titles.json` and point at the
    wrong file -- or none -- while session-save.sh names it by concatenation.
    """
    return Path(str(toml).removesuffix(".toml") + ".titles.json")


# Um par com uma metade maior que isto não é uma sessão de verdade -- achado
# da revisão de segurança do marketplace (issue #6243): esta é exatamente a
# leitura que alimenta `omasession status --json`, e por extensão o painel
# QML. Importa read_capped_path de lib/safe_fs.py em vez de duplicar a
# função -- achado omasession-16 (rev-2): a constante já tinha virado um
# import na rodada 14, mas a função que a usa continuava copiada, idêntica,
# aqui e em lib/captured.py. OSError é o que os dois chamadores abaixo já
# tratam como "esta metade não presta, cai pra geração anterior".
def _read_capped(path: Path) -> str:
    return read_capped_path(path).decode()


def read_pair(toml: Path) -> dict:
    """Everything needed to judge a pair, without judging it here.

    `state` is one of:
      ok        as tomls and sidecars go, this pair proves it belongs together
      legacy    neither half is stamped -- written before generations existed,
                so it cannot be proven, but it was never torn either
      torn      the two halves came from different saves, or one is stamped and
                the other is not, which means the unstamped one is stale
      partial   the toml is fine and the sidecar is missing or unreadable
      broken    the toml itself is missing or does not parse
    """
    result = {"state": "broken", "windows": [], "titles": [], "toml": toml}
    if not toml.is_file():
        result["why"] = "no session file"
        return result
    try:
        doc = tomllib.loads(_read_capped(toml))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        result["why"] = f"session file does not parse: {exc}"
        return result

    result["windows"] = doc.get("window", [])
    gen_toml = str(doc.get("omasession", {}).get("generation", ""))

    side = sidecar_for(toml)
    if not side.is_file():
        result["state"] = "partial"
        result["why"] = "no title sidecar"
        return result
    try:
        data = json.loads(_read_capped(side))
    except (OSError, json.JSONDecodeError) as exc:
        result["state"] = "partial"
        result["why"] = f"sidecar does not parse: {exc}"
        return result

    result["titles"] = data.get("windows", [])
    gen_side = str(data.get("generation", ""))

    # Um par declarado parcial tem selos iguais e coberturas diferentes: o
    # sidecar descreve a tela inteira, o toml só o que o writer conseguiu. Casar
    # títulos contra esse subconjunto atribui janelas de browser a slots que não
    # existem, então os títulos são descartados e a razão é dita.
    if data.get("partial"):
        written = data.get("windowsWritten")
        result["partial"] = True
        result["partial_why"] = (
            f"saved as partial ({written} of {len(result['titles'])} windows "
            f"were written); titles cover more than the session does")

    if gen_toml and gen_side:
        result["state"] = "ok" if gen_toml == gen_side else "torn"
        if result["state"] == "torn":
            result["why"] = f"different saves ({gen_toml} vs {gen_side})"
    elif not gen_toml and not gen_side:
        # Par escrito antes de existirem gerações. Não é demonstrável, mas
        # também nunca passou por uma publicação em duas metades.
        result["state"] = "legacy"
    else:
        # Uma metade selada e a outra não: a que não tem selo ficou para trás de
        # uma publicação interrompida. Aceitar isso restauraria as janelas de uma
        # captura com os títulos de outra.
        result["state"] = "torn"
        result["why"] = ("one half is stamped and the other is not; "
                         "the unstamped half is stale")
    return result


def load_pair(path: Path) -> tuple[list[dict], list[dict], Path]:
    """The session to restore, preferring a pair that proves it is one.

    Publishing is two renames, and two renames are not a transaction. Rather
    than pretend otherwise, both halves carry the generation they came from, and
    anything that is not demonstrably one capture falls back to the previous
    generation. A slightly older session that is internally consistent beats a
    current one that is not: restoring a torn pair matches browser windows
    against titles from a different capture and silently mixes two sessions.

    Returning an empty session here would be worse than failing. An earlier
    version did exactly that for an unparseable toml -- it returned no windows,
    never looked at the previous generation, and main() reported `0/0 placed`
    and exited 0. Reporting success it never earned is the failure this whole
    project exists to catch, so `usable` is what the caller checks.
    """
    current = read_pair(path)
    prev_path = Path(str(path).removesuffix(".toml") + ".prev.toml")

    if current["state"] in ("ok", "legacy") and current.get("partial"):
        print(f"! {path.name}: {current['partial_why']}")
        return current["windows"], [], sidecar_for(path)

    if current["state"] in ("ok", "legacy"):
        if current["titles"]:
            print(f"title sidecar: {len(current['titles'])} window(s) "
                  f"from {sidecar_for(path).name}")
        return current["windows"], current["titles"], sidecar_for(path)

    print(f"! {path.name}: {current.get('why', current['state'])}")

    # Qualquer estado não demonstrável tenta a geração anterior -- inclusive
    # toml quebrado e sidecar ausente, não só selos divergentes.
    previous = read_pair(prev_path)
    if previous["state"] in ("ok", "legacy") and previous["windows"]:
        print(f"  using the previous generation from {prev_path.name} instead "
              f"({len(previous['windows'])} window(s))")
        return previous["windows"], previous["titles"], sidecar_for(prev_path)

    if current["state"] == "broken":
        print("  and no usable previous generation -- nothing to restore",
              file=sys.stderr)
        return [], [], sidecar_for(path)

    print("  no consistent previous generation; restoring windows without titles")
    return current["windows"], [], sidecar_for(path)


def excluded_app_ids() -> set:
    """Apps left out of a full restore: OMASESSION_EXCLUDED_APPS (csv of
    registry ids) when set, else the legacy OMASESSION_APP_RESTORE_GHOSTTY."""
    env = os.environ.get("OMASESSION_EXCLUDED_APPS")
    if env is not None:
        return set(apps_registry.parse_ids(env))
    if os.environ.get("OMASESSION_APP_RESTORE_GHOSTTY", "true") == "false":
        return {"ghostty"}
    return set()


def main() -> int:
    app_filter = None
    if len(sys.argv) > 1 and sys.argv[1] == "--app":
        if len(sys.argv) < 3:
            print("--app requires an app class", file=sys.stderr)
            return 1
        app_filter = sys.argv[2]
        path = Path(sys.argv[3]) if len(sys.argv) > 3 else SESSION
    else:
        path = Path(sys.argv[1]) if len(sys.argv) > 1 else SESSION
    if not path.is_file():
        print(f"no session file at {path}", file=sys.stderr)
        return 1

    windows, titles, sidecar = load_pair(path)
    # load_pair may fall back to the previous generation; the log describes and
    # keeps the pair that was actually replayed, never the one it rejected.
    prev_path = Path(str(path).removesuffix(".toml") + ".prev.toml")
    used = prev_path if sidecar == sidecar_for(prev_path) else path
    state_dir = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "omasession"
    for line in restore_log.context_lines(restore_log.trigger_from_env(), used, windows,
                                          state_dir, _log.name if _log else None,
                                          asked=path, window_timeout=WINDOW_TIMEOUT):
        print(line)
    if _log:
        _log.keep_session(used, sidecar if titles else None)
    print()
    if not windows:
        print("nothing to restore", file=sys.stderr)
        return 1

    # Older snapshots can still contain the command from an Omarchy menu
    # terminal. Drop the window before app selection and layout planning.
    saved_count = len(windows)
    windows = [w for w in windows if w.get("app_id") != OMARCHY_MENU_TERMINAL]
    titles = [t for t in titles if t.get("class") != OMARCHY_MENU_TERMINAL]
    skipped = saved_count - len(windows)
    if skipped:
        print(f"skipping {skipped} temporary Omarchy menu terminal window(s)")
        if not windows and not app_filter:
            print("nothing to restore")
            return 0

    all_windows = list(windows)
    policy_skipped = False
    if app_filter:
        filter_classes = {app_filter}
        known = apps_registry.app_for_class(app_filter)
        if known:
            filter_classes |= known.classes
        windows = [w for w in windows if w.get("app_id", "") in filter_classes]
        titles = [t for t in titles if t.get("class", "") in filter_classes]
        if not windows:
            print(f"no saved windows for {app_filter}", file=sys.stderr)
            return 1
    else:
        excluded_ids = excluded_app_ids()
        for app in apps_registry.APPS:
            if app.id not in excluded_ids:
                continue
            skipped = sum(1 for w in windows if w.get("app_id", "") in app.classes)
            if skipped:
                policy_skipped = True
                windows = [w for w in windows if w.get("app_id", "") not in app.classes]
                titles = [t for t in titles if t.get("class", "") not in app.classes]
                print(f"skipping {skipped} {app.label} window(s): "
                      "excluded by restoreExcludedApps")

    if not windows:
        if policy_skipped:
            print("nothing to restore: all saved windows excluded by restoreExcludedApps")
            return 0
        print("nothing to restore", file=sys.stderr)
        return 1

    print(f"restoring {len(windows)} window(s) from {path}\n")

    embedded_titles = [
        {
            "class": spec.get("app_id", ""),
            "title": spec.get("title", ""),
            "workspace": spec.get("workspace"),
        }
        for spec in windows if spec.get("title")
    ]
    title_records = titles or embedded_titles
    browser_specs: dict[str, list[dict]] = {}
    plain: list[dict] = []
    for spec in windows:
        app = spec.get("app_id", "")
        if app in BROWSERS:
            browser_specs.setdefault(app, []).append(spec)
        else:
            plain.append(spec)

    # Windows a killed earlier restore left parked come back first.
    if release_parked():
        print("released windows an earlier restore left parked")

    claimed: set[str] = set()
    started = time.monotonic()
    ok = 0
    global _staged
    if restore_order_enabled(os.environ.get("OMASESSION_RESTORE_ORDER", "auto")):
        _staged = []
    try:
        for app, specs in browser_specs.items():
            ok += restore_browser(app, specs, title_records, claimed)
        reserve_existing(plain, mapped())
        for i, spec in enumerate(plain, start=1):
            ok += restore(spec, claimed, i, len(plain), later_launches(plain, i))
    finally:
        # Also on an exception: a window left parked would be hidden for good.
        place_staged()
    # Groups collapse several windows into one tile, so they have to exist
    # before the split tree is rebuilt from those tiles.
    grouped = restore_groups(windows, hypr, lua, all_specs=all_windows)
    # Retain excluded apps on affected desks for the completeness check. An
    # app-only restore must not stretch half of a saved layout over the desk
    # just because its other apps have not been opened yet.
    affected_workspaces = {str(w.get("workspace", "1")) for w in windows}
    layout = restore_tiled([w for w in all_windows
                            if str(w.get("workspace", "1")) in affected_workspaces], hypr, lua)
    elapsed = time.monotonic() - started

    # Report against the screen, not against our own bookkeeping: reporting
    # success without looking is exactly how hyprresume claims 6/6 on an empty
    # desktop.
    on_screen = mapped()
    print(f"\n{ok}/{len(windows)} placed in {elapsed:.0f}s")
    print(f"windows actually on screen: {len(on_screen)}")
    for c in sorted(on_screen, key=lambda c: (c["workspace"]["id"], c["class"])):
        w, h = c["size"]
        print(f"  ws{c['workspace']['id']}  {c['class']}  {w}x{h}  float={c['floating']}")
    return 0 if ok == len(windows) and not layout.failed and grouped.restored == grouped.planned else 2


_log: restore_log.RestoreLog | None = None


def run_logged() -> int:
    """Persist restore diagnostics without making logging a restore failure."""
    global _log
    state_dir = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "omasession"
    _log = restore_log.RestoreLog(state_dir, restore_log.trigger_from_env())
    chunks = [time.strftime("Restore started %Y-%m-%d %H:%M:%S %Z\n")]
    _log.publish("".join(chunks))

    class Tee:
        def __init__(self, stream):
            self.stream = stream

        def write(self, text):
            self.stream.write(text)
            self.stream.flush()
            chunks.append(text)
            if "\n" in text:
                _log.publish("".join(chunks))
            return len(text)

        def flush(self):
            self.stream.flush()

    rc = None  # stays None when a signal stops the restore: "interrupted"
    try:
        with contextlib.redirect_stdout(Tee(sys.stdout)), contextlib.redirect_stderr(Tee(sys.stderr)):
            try:
                rc = main()
            except Exception:
                traceback.print_exc()
                rc = 1
                return rc
            # After the windows are placed, and only when the restore ended on
            # its own: a SIGTERM (logout, shutdown) unwinds past this, so a
            # stopping session never waits on the journal.
            if _log.trigger == "login":
                print()
                for line in restore_log.previous_boot_lines():
                    print(line)
            return rc
    finally:
        _log.publish("".join(chunks))
        _log.finish(rc, "".join(chunks))
        _log.close()


def exit_on_signal(signum, _frame) -> None:
    """SIGTERM/SIGHUP (logout, a killed shell) unwind through the finally
    blocks, so parked windows still get placed."""
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, exit_on_signal)
    signal.signal(signal.SIGHUP, exit_on_signal)
    sys.exit(run_logged())
