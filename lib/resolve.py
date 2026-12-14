#!/usr/bin/env python3
"""Resolve a mapped window back to a command that reopens it.

This is the piece the whitelist approach cannot reach. A launcher keyed off a
fixed list of known classes returns nothing for anything outside it;
hyprresume does resolve arbitrary apps, but it has been unmaintained since March
2026 and is the last dependency this plugin has. Owning the resolver is the same
work as removing that dependency (docs/plans/003).

Four paths, tried in this order, because the cheap one is also the most
misleading:

  .desktop   the class is matched against StartupWMClass and against the entry
             id, and the Exec= line -- minus its field codes -- is the command.
             This is what brings back nautilus and obsidian with no user
             configuration at all.
  cgroup     systemd names the scope after the launcher, so a Flatpak reads as
             app-flatpak-<appid>-<pid>.scope. Needed because /proc/<pid>/cmdline
             for a Flatpak shows bwrap, not the application.
  cmdline    last resort. It is right for a plain binary and wrong in the two
             cases that matter most: a browser's line contains none of its URLs,
             and an Electron app shows the packaged binary's private path.
  (none)     saying so is a result. A window we cannot resolve must be reported,
             not silently dropped -- that is how a restore reports success it
             never earned.

Standard library only: this runs at login, before anything is guaranteed to be
installed.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ghostty_surfaces  # noqa: E402

# Exec= field codes, to strip. %% is an escaped percent and is left alone here
# because it is handled before the split.
FIELD_CODES = re.compile(r'(?<!%)%[uUfFickvmdDnNs]')

# Terminals take their working directory as an argument. The class is what
# Hyprland reports; the flag is what the emulator accepts.
TERMINAL_CWD_FLAG = {
    "foot": "--working-directory",
    "Alacritty": "--working-directory",
    "kitty": "--directory",
    "com.mitchellh.ghostty": "--working-directory",
    "ghostty": "--working-directory",
    "org.wezfurlong.wezterm": "--cwd",
}

# Terminals confirmed to accept a bare trailing command (`foot -- cmd args`,
# no -e/-- dialect to get wrong) -- a different fact than TERMINAL_CWD_FLAG's
# cwd-flag dialect, and not assumed to be the same set. `foot` measured
# directly (docs/plans/005): `foot -D dir -- tmux new` reattaches correctly.
# `kitty` is measured indirectly but just as concretely: every real kitty
# window in this project's own captures resolves via `cmdline` and relaunches
# correctly with its trailing args intact (README, "19/19", two custom kitty
# classes). Alacritty/ghostty/wezterm are not in this set because nothing in
# this project has ever launched one -- not because they are known to differ.
TRAILING_ARGV_TERMINALS = {"foot", "kitty"}

# Applications that own every one of their windows from a single process. There
# is no point launching one per saved window: the second invocation talks to the
# first and exits. The replay asks the app to restore its own windows instead.
SINGLE_INSTANCE = {
    "chromium", "google-chrome", "brave-browser", "vivaldi-stable", "helium",
    "microsoft-edge", "firefox", "code", "org.gnome.Nautilus",
}


def xdg(name: str, fallback: str) -> str:
    """An XDG variable, treating empty as unset -- which the spec requires.

    `os.environ.get(name, fallback)` returns "" for a variable that is set but
    empty, and "".split(":") yields nothing usable. Measured: with an empty
    XDG_DATA_DIRS the index drops from 139 entries to 32. That matters more than
    it looks, because the resolver runs at login, which is exactly the context
    where a minimal environment shows up.
    """
    value = os.environ.get(name, "")
    return value if value.strip() else fallback


def data_dirs() -> list[Path]:
    """XDG application directories, most specific first."""
    home = Path(xdg("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    system = xdg("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    dirs = [home] + [Path(p) for p in system.split(":") if p]
    # Flatpak exports live outside XDG_DATA_DIRS on some setups.
    dirs += [Path.home() / ".local/share/flatpak/exports/share",
             Path("/var/lib/flatpak/exports/share")]
    return [d / "applications" for d in dirs]


def parse_desktop(path: Path) -> dict | None:
    """The [Desktop Entry] fields we care about, or None if it is not usable."""
    entry, in_section = {}, False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            # Only the main section. Actions carry their own Exec= lines and
            # picking one of those up launches "New Window" instead of the app.
            in_section = line == "[Desktop Entry]"
            continue
        if not in_section or "=" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        entry[key.strip()] = value.strip()
    if not entry.get("Exec"):
        return None
    if entry.get("Hidden", "").lower() == "true":
        return None
    if entry.get("Type", "Application") != "Application":
        return None
    return entry


# Quem reivindica uma classe, e com que autoridade. StartupWMClass é a entrada
# declarando "as janelas com esta classe são minhas"; o nome do arquivo apenas
# coincide com ela. Uma reivindicação declarada vence uma coincidência.
CLAIM_DECLARED, CLAIM_FILENAME = 2, 1


def desktop_index() -> dict[str, dict]:
    """Map lowercased class names to desktop entries.

    Two keys per entry, because neither alone is reliable: StartupWMClass is
    authoritative when present but most entries omit it, and the entry id
    matches the class for the majority that do.

    Precedence used to be "whichever file was read first", which is not
    authority -- it is alphabetical order wearing a costume. Now: a declared
    StartupWMClass beats a filename that merely coincides, and among equals the
    most specific data directory wins, so a user override in ~/.local/share
    beats /usr/share.

    Some collisions cannot be resolved from the data at all. On this machine
    both `com.rtosta.zapzap.desktop` and `com.rtosta.zapzap.nogpu.desktop`
    declare StartupWMClass=zapzap with different Exec lines, and neither is
    NoDisplay: there is nothing in the files that says which one owns the
    window. The pick stays deterministic, and the runners-up are recorded so
    `omasession resolve` can say the choice was a coin toss rather than present
    it as a fact.
    """
    index: dict[str, dict] = {}
    for depth, directory in enumerate(data_dirs()):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.desktop")):
            entry = parse_desktop(path)
            if entry is None:
                continue
            entry["_path"] = str(path)
            claims = [(path.stem, CLAIM_FILENAME)]
            if entry.get("StartupWMClass"):
                claims.append((entry["StartupWMClass"], CLAIM_DECLARED))
            for key, claim in claims:
                key = key.lower()
                current = index.get(key)
                if current is None:
                    index[key] = dict(entry, _claim=claim, _depth=depth, _rivals=[])
                    continue
                mine = (claim, -depth)
                theirs = (current["_claim"], -current["_depth"])
                # Rival só é quem empata em autoridade E propõe outro comando.
                # Uma entrada que perdeu por autoridade não é uma ambiguidade --
                # é precedência resolvida, e chamá-la de empate transformaria o
                # caso normal (override do usuário sobre o do sistema) em ruído.
                tie = mine == theirs and entry["Exec"] != current["Exec"]
                if mine > theirs:
                    index[key] = dict(entry, _claim=claim, _depth=depth,
                                      _rivals=current["_rivals"])
                elif tie:
                    current["_rivals"] = current["_rivals"] + [entry["Exec"]]
    return index


def exec_argv(exec_line: str) -> list[str]:
    """The Exec= line as argv, with field codes removed.

    A leftover %U turns into a literal argument the application then tries to
    open as a file, which is why this cannot just be shlex.split.
    """
    cleaned = FIELD_CODES.sub("", exec_line).replace("%%", "%")
    try:
        argv = shlex.split(cleaned)
    except ValueError:
        argv = cleaned.split()
    # env VAR=1 prog ... -- keep it; it is part of how the entry expects to run.
    return [a for a in argv if a]


def from_cgroup(pid: int) -> list[str] | None:
    """Flatpak app id from the systemd scope, when there is one.

    /proc/<pid>/cmdline for a Flatpak shows bwrap and its sandbox arguments;
    the scope name is the only place the application id survives.
    """
    try:
        text = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    match = re.search(r"app-flatpak-([A-Za-z0-9_.\-]+?)-\d+\.scope", text)
    if match:
        return ["flatpak", "run", match.group(1)]
    return None


def from_cmdline(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    if not argv:
        return None
    # Chromium and Electron rewrite their process title, collapsing argv into
    # one space-joined string with no NUL separators. Taken as-is, command()
    # quotes it as a single word and uwsm reports 'Path "<whole line>" does
    # not exist'. Only split when the whole string is not itself a real path.
    if len(argv) == 1 and " " in argv[0] and not Path(argv[0]).exists():
        argv = argv[0].split()
    return argv


# Processes whose cwd IS the answer, and processes whose cwd merely looks like
# one. A multiplexer client runs wherever it was launched; the shell the user is
# actually in belongs to the server, in a different process tree entirely.
SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh", "csh",
          "nu", "elvish", "xonsh", "ion"}
MULTIPLEXERS = {"tmux", "tmux: client", "screen", "abduco", "dtach", "zellij"}


def _comm(pid: str) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def _children(pid) -> list[str]:
    """Return descendants reported by every thread of a process."""
    try:
        children = set()
        for task in Path(f"/proc/{pid}/task").iterdir():
            try:
                children.update((task / "children").read_text().split())
            except OSError:
                continue
        try:
            return sorted(children, key=lambda value: int(value))
        except ValueError:
            return sorted(value for value in children if value.isdigit())
    except OSError:
        return []


def child_cwd(pid: int, address: str = "") -> tuple[str | None, str]:
    """The directory a terminal's shell is in, and why, or (None, reason).

    /proc/<pid>/cwd is the emulator's own -- wherever it was started, almost
    never what the user sees -- so the answer is in a descendant. But taking the
    first child is wrong in a way that is invisible: on this machine every kitty
    window's first children are `kitten` and `tmux: client`, all reporting the
    home directory, while the shells the user is actually in live inside the
    tmux server, in another tree. Restoring those windows to $HOME would look
    like a success.

    Nor is "the first thing that looks like a shell" enough, which is what an
    earlier version did. Two cases make it guess:

      * a terminal process serving more than one window has several sibling
        shells, in different directories, and a pid alone cannot say which
        window belongs to which -- so the first one is a coin toss;
      * a shell whose own child is a multiplexer client is sitting in whatever
        directory tmux was started from, not in the user's pane.

    Both now return no directory and a reason. An honest "not recovered" beats a
    confident wrong one: the wrong directory is indistinguishable from success
    until the user looks at the prompt.

    The first case has one exact answer for Ghostty, whose single-instance mode
    serves every window from one process: given the window's address, the
    surfaces lib/ghostty_surfaces.py mapped to it name its own shells, by the
    GHOSTTY_SURFACE_ID each was started with. Nothing is read from the title,
    which the program running in the terminal sets to whatever it likes.
    """
    candidates: list[tuple[str, str, str]] = []   # (cwd, comm, pid)
    saw_mux = False
    seen, queue = set(), [(str(pid), 0)]
    while queue:
        current, depth = queue.pop(0)
        if current in seen or depth > 3:
            continue
        seen.add(current)
        for kid in _children(current):
            comm = _comm(kid)
            if comm in MULTIPLEXERS:
                saw_mux = True
                continue
            if comm in SHELLS:
                # Um shell que é pai de um multiplexador está no diretório de
                # onde o tmux foi lançado, não no painel em que o usuário está.
                if any(_comm(g) in MULTIPLEXERS for g in _children(kid)):
                    saw_mux = True
                    continue
                try:
                    candidates.append((os.readlink(f"/proc/{kid}/cwd"), comm, kid))
                except OSError:
                    pass
                continue
            queue.append((kid, depth + 1))

    distinct = {cwd for cwd, _, _ in candidates}
    if len(distinct) == 1:
        return candidates[0][0], f"shell: {candidates[0][1]}"
    if len(distinct) > 1:
        surfaces = set(ghostty_surfaces.surfaces_of_window(address)) if address else set()
        if surfaces:
            mine = {cwd for cwd, _, kid in candidates
                    if ghostty_surfaces.surface_of(kid) in surfaces}
            if len(mine) == 1:
                return mine.pop(), "shell of this window's Ghostty surface"
            if len(mine) > 1:
                return None, (f"{len(mine)} terminals in this window, "
                              f"in different directories")
        return None, (f"{len(distinct)} shells under this terminal; "
                      f"cannot tell which one is this window")
    if saw_mux:
        return None, "cwd lives in the multiplexer server, not in this tree"
    return None, "no shell found under the terminal"


def tmux_session(pid: int) -> tuple[str | None, str | None, str]:
    """The tmux session a terminal's own client is attached to, or (None, None, why).

    Returns (session_name, pane_cwd, why). pane_cwd is tmux's own record of
    the attached client's active pane -- a bonus, not the point: the reattach
    itself is what matters, this just lets the panel say a real directory
    instead of "not recoverable" for a window that is, in fact, going to
    recover it.

    Measured 2026-09-10 (docs/plans/005): a terminal window whose content lives
    in a tmux client resolves today via .desktop/cmdline same as any other
    terminal -- the resolved command reopens the emulator, not the session, and
    a real reboot confirmed the result: two windows came back running a bare
    shell in $HOME, no tmux server even started. tmux itself already tracks
    which session a client is attached to; asking it is cheaper and more
    correct than inferring it from the process tree the way child_cwd() must
    for a plain cwd.

    Deliberately narrower than child_cwd(): only the default tmux socket is
    queried (a client on a different `-L`/`-S` socket is invisible to
    `tmux list-clients` here, same honest gap as the multiplexers child_cwd()
    does not attempt). A terminal serving more than one tmux client cannot say
    which one is this window's, same ambiguity and same refusal as child_cwd().
    """
    clients: list[str] = []
    seen, queue = set(), [(str(pid), 0)]
    while queue:
        current, depth = queue.pop(0)
        if current in seen or depth > 3:
            continue
        seen.add(current)
        for kid in _children(current):
            if _comm(kid) == "tmux: client":
                clients.append(kid)
                continue
            queue.append((kid, depth + 1))

    if not clients:
        return None, None, "no tmux client under this terminal"
    if len(clients) > 1:
        return None, None, (f"{len(clients)} tmux clients under this terminal; "
                            f"cannot tell which one is this window")

    try:
        # Tab, não espaço: tmux aceita espaço em nome de sessão (medido na
        # revisão desta rodada -- "Contratos Thera" é um nome real em uso
        # neste projeto), e um separador que o valor pode conter corrompe
        # tanto o nome quanto o cwd em silêncio. `#{pane_current_path}` em vez
        # de `#{session_path}`: o segundo é o diretório de LANÇAMENTO da
        # sessão, não o do painel ativo -- duas sessões reais aqui mostravam
        # `~` enquanto o painel ativo estava noutro lugar.
        out = subprocess.run(
            ["tmux", "list-clients", "-F",
             "#{client_pid}\t#{session_name}\t#{pane_current_path}"],
            capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None, None, "tmux not reachable"
    if out.returncode != 0:
        return None, None, "no tmux server on the default socket"

    target = clients[0]
    for line in out.stdout.splitlines():
        client_pid, _, rest = line.partition("\t")
        name, _, path = rest.partition("\t")
        if client_pid == target:
            return name, (path or None), f"tmux client {target}"
    return None, None, "tmux client not listed by list-clients (already detached?)"


# --- agents inside a tmux pane (docs/plans/007) ---------------------------
#
# After a reboot tmux is empty (the user's resurrect has not saved since
# February), so a session comes back as a shell. The program that mattered is
# the agent, and only an agent from this closed list comes back: relaunching
# whatever was in the foreground (a build, an `rm`) would run it again at login.
AGENT_PROGRAMS = {"claude"}
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_AGENT_JSON = 64 * 1024


def _stat_fields(pid) -> list[str] | None:
    """Fields of /proc/<pid>/stat after the command name, starting at field 3."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rpartition(")")[2].split()


def _parent(pid) -> int | None:
    fields = _stat_fields(pid)
    try:
        return int(fields[1]) if fields else None
    except (IndexError, ValueError):
        return None


def _proc_start(pid) -> str | None:
    """Start tick of `pid` (field 22): tells a live process from a reused pid."""
    fields = _stat_fields(pid)
    return fields[19] if fields and len(fields) > 19 else None


def _claude_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".claude"


def _read_small_file(path: Path, cap: int) -> tuple[bytes | None, str]:
    """`path`'s bytes, or (None, why) when it is not a plain file within `cap`.

    The file is another program's and can be swapped between a check and a
    read, so the checks run on the opened descriptor. O_NONBLOCK keeps a FIFO
    from stalling the open, O_NOFOLLOW refuses a symlink, and the read stops
    one byte past the cap.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "claude session file is not a regular file"
        if info.st_size > cap:
            return None, "claude session file is larger than expected"
        raw = os.read(fd, cap + 1)
    finally:
        os.close(fd)
    if len(raw) > cap:
        return None, "claude session file is larger than expected"
    return raw, "ok"


def claude_conversation(pid: int) -> tuple[dict | None, str]:
    """The Claude Code conversation process `pid` holds, or (None, why).

    `~/.claude/sessions/<pid>.json` is the process's own record, current after a
    /clear or /resume, which the --resume in its cmdline is not (plan 007: 3 of
    37 processes showed the old one). It is internal and undocumented, so every
    field is checked and anything unexpected means no guess: the window then
    comes back as before, in its folder.
    """
    base = _claude_dir()
    path = base / "sessions" / f"{pid}.json"
    try:
        raw, why = _read_small_file(path, MAX_AGENT_JSON)
    except OSError:
        return None, f"no claude session file for pid {pid}"
    if raw is None:
        return None, why
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "claude session file is not valid JSON"
    if not isinstance(data, dict) or data.get("pid") != pid:
        return None, "claude session file is for another process"
    started = _proc_start(pid)
    if started is None or str(data.get("procStart")) != started:
        return None, "claude session file belongs to another process (pid reused)"
    session = data.get("sessionId")
    if not isinstance(session, str) or not _UUID.match(session):
        return None, "claude session id is not a UUID"
    cwd = data.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or "\0" in cwd:
        return None, "claude session has no usable folder"
    # Only a conversation with a message has a transcript, and --resume says
    # "No conversation found" without one. The project folder name is Claude's
    # own rule, so look for the file instead of rebuilding it.
    if not any((base / "projects").glob(f"*/{session}.jsonl")):
        return None, "no transcript yet (conversation has no message)"
    return {"session": session, "cwd": cwd}, "ok"


def _under_herdr(pid: int) -> bool:
    seen = set()
    current = pid
    for _ in range(64):
        current = _parent(current)
        if not current or current in seen or current == 1:
            return False
        seen.add(current)
        if "herdr" in _comm(str(current)).lower():
            return True
    return False


def tmux_agent(session: str) -> tuple[dict | None, str]:
    """The agent the one pane of tmux session `session` was running, or (None, why).

    Only a session with a single pane: with several, tmux would have to bring
    the layout back too, and nothing here does that yet, so they are said in the
    log and left alone. Returns {"kind", "session", "cwd", "shell"}.
    """
    try:
        out = subprocess.run(
            ["tmux", "list-panes", "-s", "-t", f"={session}", "-F",
             "#{pane_pid}\t#{pane_current_path}"],
            capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None, "tmux not reachable"
    if out.returncode != 0:
        return None, "tmux could not list that session's panes (session gone?)"
    panes = [line.split("\t", 1)[0] for line in out.stdout.splitlines() if line]
    if len(panes) != 1:
        return None, (f"{len(panes)} panes in the tmux session; "
                      f"only a session with one pane is resumed")
    try:
        shell_pid = int(panes[0])
    except ValueError:
        return None, "tmux gave no pane pid"
    foreground = _tpgid(shell_pid)
    if not foreground or foreground == shell_pid:
        return None, "pane is at the shell prompt"
    name = _comm(str(foreground))
    if name not in AGENT_PROGRAMS:
        return None, "foreground program is not a program we resume"
    if _under_herdr(foreground):
        return None, "pane belongs to herdr, which resumes its own agents"
    found, why = claude_conversation(foreground)
    if found is None:
        return None, why
    return {"kind": name, **found, "shell": _comm(str(shell_pid))}, "ok"


def with_agent(argv: list[str], agent: dict) -> list[str] | None:
    """`argv` (`... tmux new -A -s NAME`) changed to resume `agent` in NAME.

    With -A tmux attaches to a session that still exists and ignores the
    command, so this only matters when it does not (after a reboot). The
    command is built here from the id and the folder: no flag of the old
    process is copied, so a --dangerously-skip-permissions does not come back.
    None for any other launch, which is left as it is.
    """
    if (len(argv) < 5 or argv[-5:-1] != ["tmux", "new", "-A", "-s"]
            or not argv[-1] or agent.get("kind") not in AGENT_PROGRAMS):
        return None
    session, cwd = agent.get("session"), agent.get("cwd")
    if (not isinstance(session, str) or not _UUID.match(session)
            or not isinstance(cwd, str) or not os.path.isabs(cwd) or "\0" in cwd):
        return None
    shell = agent.get("shell")
    resume = in_shell({"shell_name": shell if shell in WRAP_SHELLS else "bash",
                       "argv": [agent["kind"], "--resume", session]})
    return argv + ["-c", cwd, shlex.join(resume)]


# `env` flags that take a separate value, so skip_env_wrapper() does not
# mistake the value for the real binary. Measured real case in this project's
# own .desktop set: `Exec=env -u http_proxy ... zapzap`.
_ENV_FLAGS_WITH_VALUE = {"-u", "--unset", "-C", "--chdir"}


def skip_env_wrapper(argv: list[str]) -> list[str]:
    """`argv` with a leading `env [OPTIONS] [KEY=VALUE...]` past, so whoever
    looks at argv[0] sees the program env is launching, not env itself.

    .desktop entries use `env` to set variables for launchers that take none
    as flags -- exec_argv() leaves it alone on purpose, it is not ours to
    remove from the recorded command, only to see past when classifying which
    terminal this is. Round 5 skipped `KEY=VALUE` tokens but not `env` itself,
    which has neither `-` nor `=` and so was never skipped -- found in round 6
    by both reviewers, measured against the exact .desktop this project cites.
    """
    if not argv or Path(argv[0]).name != "env":
        return argv
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in _ENV_FLAGS_WITH_VALUE:
            i += 2
        elif tok.startswith("-"):
            i += 1
        elif "=" in tok:
            i += 1
        else:
            break
    return argv[i:]


def child_command_start(argv: list[str]) -> int | None:
    """Index in `argv` where the terminal's own flags end and whatever it was
    told to run begins, or None if there is nothing after the terminal itself.

    `--` is authoritative when present -- everything after it is the child,
    everything before is the terminal's, full stop, no guessing which `tmux`
    among several is the option value and which is the program (round 6:
    `foot --title tmux -- tmux attach` has "tmux" twice, and a basename check
    with no regard for position picked the wrong one, both reviewers measured
    it independently).

    Without `--`, foot's own launch of Herdr is the shape to get right:
    `foot --app-id=X cmd`, no separator. The first token that is not itself a
    flag AND whose preceding token cannot have consumed it as a value (a
    self-contained `--flag=value` cannot; a bare `-flag`/`--flag` might) is
    where the child starts. Imperfect for a terminal flag not on this project's
    radar that takes a separate-token value, but foot and kitty -- the only
    two this fires for -- do not have one that matters here.
    """
    if "--" in argv:
        return argv.index("--") + 1
    for i in range(1, len(argv)):
        tok = argv[i]
        if tok.startswith("-"):
            continue
        prev = argv[i - 1]
        if prev.startswith("-") and "=" not in prev:
            continue
        return i
    return None


# Chromium-family app windows (`--app=URL`, Omarchy's web apps) get a Wayland
# class of "<browser>-<host>_<path>-<profile>", with every "/" in the path and
# the space in "Profile 4" turned into "_": `brave --profile-directory="Profile
# 4" --app=https://x.com/` shows up as "brave-x.com__-Profile_4". Chromium and
# Chrome both use "chrome-", so the prefix alone does not say which browser it
# was. The class is all there is to relaunch it from -- the window shares its
# process and command line with every other window of the browser.
APP_WINDOW = re.compile(
    r"^(?P<browser>brave|chrome|chromium|google-chrome|vivaldi|microsoft-edge)-"
    r"(?P<name>[^_]+_.*)-(?P<profile>Default|Profile_\d+|Guest_Profile)$")
APP_BROWSER_BINARY = {
    "brave": "brave",
    # Without a process to ask, Omarchy's default browser.
    "chrome": "chromium",
    "chromium": "chromium",
    "google-chrome": "google-chrome-stable",
    "vivaldi": "vivaldi-stable",
    "microsoft-edge": "microsoft-edge-stable",
}
# The browser's process name (/proc/<pid>/comm) to the command that starts it.
APP_BROWSER_COMM = {
    "brave": "brave",
    "chromium": "chromium",
    "chrome": "google-chrome-stable",
    "vivaldi-bin": "vivaldi-stable",
    "msedge": "microsoft-edge-stable",
    # Helium's app windows use the "chrome-" class prefix too.
    "helium": "helium-browser",
}
WEBAPP_URL = re.compile(r"(?:--app=|omarchy-launch-webapp\s+)[\"']?(https?://[^\s\"']+)")


def app_window_name(url: str) -> str | None:
    """The "<host>_<path>" part of an app window's class for `url`."""
    match = re.match(r"^https?://([^/?#]+)([^?#]*)", url)
    if not match:
        return None
    host, path = match.group(1), match.group(2) or "/"
    return (host + "_" + path).replace("/", "_")


def app_window_label(klass: str, index: dict[str, dict] | None = None) -> str | None:
    """A person's name for an app window: its desktop entry's Name ("X"),
    else its site ("x.com"); None if `klass` is not an app window."""
    match = APP_WINDOW.match(klass)
    if not match:
        return None
    name = match.group("name")
    for entry in (index or {}).values():
        url = WEBAPP_URL.search(entry.get("Exec", ""))
        if url and app_window_name(url.group(1)) == name and entry.get("Name"):
            return entry["Name"]
    host = name.partition("_")[0]
    return host[4:] if host.startswith("www.") else host


def webapp_urls(index: dict[str, dict] | None) -> list[str]:
    """--app URLs named in desktop entries (Omarchy's web apps among them)."""
    urls = []
    for entry in (index or {}).values():
        match = WEBAPP_URL.search(entry.get("Exec", ""))
        if match:
            urls.append(match.group(1))
    return urls


def app_browser_binary(browser: str, pid: int = 0) -> str:
    """The command that starts the browser an app window belongs to.

    The window's own process says which browser it is; the class prefix is the
    fallback, and it cannot tell Chromium from Chrome.
    """
    if pid:
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            comm = ""
        if comm in APP_BROWSER_COMM:
            return APP_BROWSER_COMM[comm]
    return APP_BROWSER_BINARY[browser]


def app_window_argv(klass: str, index: dict[str, dict] | None = None,
                    pid: int = 0) -> list[str] | None:
    """How to reopen a Chromium-family app window, from its class and process.

    The URL comes from a desktop entry whose --app URL encodes to the same
    class when there is one -- exact, query string and all -- and is otherwise
    read back out of the class, which loses nothing for the usual "host/" or
    "host/path" app. The browser comes from the window's process (`pid`).
    """
    match = APP_WINDOW.match(klass)
    if not match:
        return None
    name = match.group("name")
    url = next((u for u in webapp_urls(index) if app_window_name(u) == name), None)
    if url is None:
        host, _, path = name.partition("_")
        url = f"https://{host}{path.replace('_', '/') or '/'}"
    profile = match.group("profile").replace("_", " ")
    return [app_browser_binary(match.group("browser"), pid),
            f"--profile-directory={profile}", f"--app={url}"]


def window_class(window: dict) -> str:
    return window.get("initialClass") or window.get("class") or ""


def ghostty_argv(argv: list[str], cwd: str | None) -> list[str]:
    """Make a Ghostty relaunch independent and preserve its child command.

    Ghostty's GTK single-instance default can collapse several saved windows
    into one process. Its own flags must stay before `-e`, `--command`, or
    `--`; everything after that boundary belongs to the child program.
    """
    effective = skip_env_wrapper(argv)
    if not effective:
        return argv
    prefix = argv[:len(argv) - len(effective)]
    boundary = next((i for i, arg in enumerate(effective)
                     if arg in ("-e", "--command", "--")), len(effective))
    head, tail = effective[1:boundary], effective[boundary:]
    clean: list[str] = []
    i = 0
    while i < len(head):
        arg = head[i]
        if arg.startswith("--gtk-single-instance="):
            i += 1
            continue
        if arg == "--gtk-single-instance":
            i += 2 if i + 1 < len(head) and head[i + 1] in {"true", "false"} else 1
            continue
        if cwd is not None and arg.startswith("--working-directory="):
            i += 1
            continue
        if cwd is not None and arg == "--working-directory":
            i += 2 if i + 1 < len(head) else 1
            continue
        clean.append(arg)
        i += 1
    flags = ["--gtk-single-instance=false"]
    if cwd:
        flags.append("--working-directory=" + cwd)
    return prefix + [effective[0]] + flags + clean + tail


# How each terminal binary is told to run a program instead of a shell.
# ghostty measured here (`ghostty -e flockr` relaunches the program in its own
# window); foot and kitty take it after `--`, as TRAILING_ARGV_TERMINALS notes.
TERMINAL_EXEC_FLAG = {"ghostty": "-e", "foot": "--", "kitty": "--"}


def terminal_programs(pid: int, allowed: set[str]) -> list[dict]:
    """Programs from `allowed` running in a terminal's shells, one per shell.

    A terminal window's shell is a direct child of the terminal process; what
    the user left running is that shell's child (`ghostty -> bash -> flockr`).
    Only programs the user listed count: relaunching whatever happened to be in
    the foreground -- a build, an `rm` -- would run it again at login. Each hit
    is {"shell", "shell_name", "name", "argv", "cwd"}; matching it to a window
    is the caller's job, because one terminal process can serve several windows.
    """
    found = []
    if not allowed:
        return found

    def listed(kid: str, shell: str | None) -> dict | None:
        argv = from_cmdline(int(kid))
        name = Path(argv[0]).name if argv else _comm(kid)
        if name not in allowed:
            return None
        try:
            cwd = os.readlink(f"/proc/{kid}/cwd")
        except OSError:
            cwd = None
        return {"shell": shell, "shell_name": _comm(shell) if shell else None,
                "name": name, "argv": argv or [name], "cwd": cwd}

    for child in _children(pid):
        if _comm(child) in SHELLS:
            # The window shows the shell's foreground job, not its first child:
            # a job suspended with Ctrl-Z or sent to the background is a child
            # too. At the prompt the shell is its own foreground group.
            fg = str(_tpgid(child) or "")
            if fg and fg != child and fg in _children(child):
                hit = listed(fg, child)
                if hit:
                    found.append(hit)
        else:
            # A terminal started with `-e program` (as a restore does) runs it
            # directly, with no shell in between.
            hit = listed(child, None)
            if hit:
                found.append(hit)
    return found


def with_program(argv: list[str], program: dict) -> list[str] | None:
    """`argv` (a resolved terminal launch) changed to run `program` in it.

    None when the terminal is not one we know how to hand a command to, or the
    launch already runs something of its own -- that command is left alone.
    """
    effective = skip_env_wrapper(argv)
    if not effective:
        return None
    binary = Path(effective[0]).name
    flag = TERMINAL_EXEC_FLAG.get(binary)
    if flag is None or child_command_start(effective) is not None:
        return None
    if binary == "ghostty":
        if any(a in ("-e", "--command", "--") for a in effective):
            return None
        argv = ghostty_argv(argv, program.get("cwd"))
    elif program.get("cwd") and binary in CWD_OPTIONS and os.path.isdir(program["cwd"]):
        # The program may have changed directory since the terminal opened:
        # its own directory replaces the one the terminal was started with.
        argv = drop_cwd_option(argv, binary) + [f"{CWD_OPTIONS[binary][0]}={program['cwd']}"]
    return argv + [flag] + in_shell(program)


# Shells that take `-ic` and `; exec <shell>` alike. A program relaunched
# through one gets the PATH its rc files set (mise, ~/.local/bin), and quitting
# it leaves a prompt instead of closing the window.
WRAP_SHELLS = {"bash", "zsh", "fish"}


def in_shell(program: dict) -> list[str]:
    """`program`'s argv run by the shell it was found under, or the login
    shell when it had none; the bare argv for a shell not in WRAP_SHELLS."""
    shell = program.get("shell_name") or Path(os.environ.get("SHELL", "")).name
    if shell not in WRAP_SHELLS:
        return program["argv"]
    return [shell, "-ic", f"{shlex.join(program['argv'])}; exec {shell}"]


def _tpgid(pid) -> int | None:
    """Foreground process group of `pid`'s terminal (field 8 of its stat)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rpartition(")")[2].split()[5])
    except (OSError, IndexError, ValueError):
        return None


CWD_OPTIONS = {"foot": ("--working-directory", "-D"), "kitty": ("--directory", "-d")}


def drop_cwd_option(argv: list[str], binary: str) -> list[str]:
    """`argv` without the terminal's working-directory option and its value.

    Only the exact `--opt=value`, `--opt value` and `-D value` forms: a token
    that merely starts with `-D` may be another option's value (a title).
    """
    long, short = CWD_OPTIONS[binary]
    out, skip = [], False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg in (long, short):
            skip = True
            continue
        if arg.startswith(long + "="):
            continue
        out.append(arg)
    return out


def resolve(window: dict, index: dict[str, dict] | None = None) -> dict:
    """Resolve one window. Always returns a dict; `argv` is None on failure.

    `via` is part of the result on purpose. A resolver that is wrong and a
    resolver that is right look identical from the outside until the app fails
    to open, so the path taken has to be inspectable (`omasession resolve`).
    """
    if index is None:
        index = desktop_index()

    klass = window_class(window)
    pid = int(window.get("pid") or 0)
    result = {"class": klass, "pid": pid, "argv": None, "cwd": None,
              "via": "unresolved", "single_instance": klass in SINGLE_INSTANCE,
              "note": ""}

    app_argv = app_window_argv(klass, index, pid)
    if app_argv:
        result["argv"] = app_argv
        result["via"] = "app window"
        result["note"] = "browser app window, rebuilt from its class"
        return result

    entry = index.get(klass.lower())
    if entry:
        result["argv"] = exec_argv(entry["Exec"])
        result["via"] = ".desktop"
        result["note"] = entry["_path"]
        # Declarar o empate em vez de escondê-lo: relançar pelo comando errado
        # abre a coisa errada com cara de sucesso.
        rivals = [r for r in entry.get("_rivals", []) if r != entry["Exec"]]
        if rivals:
            result["ambiguous"] = rivals
            result["note"] += f"  (+{len(rivals)} other entry claims this class)"

    if result["argv"] is None and pid:
        argv = from_cgroup(pid)
        if argv:
            result["argv"] = argv
            result["via"] = "cgroup"
            result["note"] = "flatpak"

    if result["argv"] is None and pid:
        argv = from_cmdline(pid)
        if argv:
            result["argv"] = argv
            result["via"] = "cmdline"
            result["note"] = "last resort; may not carry the app's own state"

    # A classe do Hyprland é do window manager, não do binário -- uma janela
    # com --app-id/--class custom (o próprio caso que motivou este projeto:
    # `foot --app-id=TUI.tile herdr`) tem klass="TUI.tile", que não bate com
    # nenhuma das duas tabelas abaixo mesmo sendo, de fato, um foot. Medido na
    # revisão da rodada 4: sem checar também o binário já resolvido, esse caso
    # pula o bloco inteiro -- cwd e tmux ficam sem tentar, exatamente a janela
    # que este mecanismo existe para cobrir. skip_env_wrapper() é o que torna
    # isto correto também atrás de um `env FOO=1 kitty` (rodada 6).
    resolved_bin = None
    effective_argv = skip_env_wrapper(result["argv"]) if result["argv"] else None
    if effective_argv:
        resolved_bin = Path(effective_argv[0]).name
    cwd_flag = TERMINAL_CWD_FLAG.get(klass) or TERMINAL_CWD_FLAG.get(resolved_bin)
    wants_tmux = klass in TRAILING_ARGV_TERMINALS or resolved_bin in TRAILING_ARGV_TERMINALS

    if (cwd_flag or wants_tmux) and pid:
        cwd, why = child_cwd(pid, window.get("address", ""))
        result["cwd_note"] = why
        if cwd and cwd_flag:
            result["cwd"] = cwd
            argv = result["argv"]
            if argv and resolved_bin == "ghostty":
                result["argv"] = ghostty_argv(argv, cwd)
            elif argv and not any(a.startswith(cwd_flag) for a in argv):
                # Antes do `--`, não depois: achado da rodada 6 -- `foot
                # --app-id=X -- bash` virava `foot --app-id=X -- bash
                # --working-directory=Y`, entregando o flag pro bash, não pro
                # foot -- inserir NO índice que child_command_start() devolve
                # (logo depois do `--`) empurra o flag pro lado errado do
                # separador, o mesmo tanto quanto deixá-lo no fim. O `--`,
                # quando existe, é onde o foot para de procurar flags SEUS;
                # o flag tem de ficar antes dele, não no índice que aponta
                # pro que vem depois. Sem `--`, as duas fronteiras coincidem.
                flag_arg = f"{cwd_flag}={cwd}"
                if "--" in argv:
                    insert_at = argv.index("--")
                else:
                    insert_at = child_command_start(argv)
                if insert_at is None:
                    result["argv"] = argv + [flag_arg]
                else:
                    result["argv"] = argv[:insert_at] + [flag_arg] + argv[insert_at:]
        elif not cwd and wants_tmux:
            # child_cwd() found no shell of its own -- the usual reason is a
            # tmux client sitting where the shell should be. Reattaching to
            # its session is a better answer than the cwd we cannot get: the
            # window comes back inside the right session instead of a bare
            # shell in $HOME, and tmux answers its own pane's cwd from there.
            session, session_path, tmux_why = tmux_session(pid)
            result["tmux_note"] = tmux_why
            if session and result["argv"]:
                argv = result["argv"]
                # child_command_start(), não "primeiro token cujo basename é
                # tmux": achado da rodada 6, dos dois revisores, com o mesmo
                # contra-exemplo -- `foot --title tmux -- tmux attach` tem
                # "tmux" duas vezes, uma como VALOR de --title, outra como o
                # programa de verdade depois do --. Uma busca cega pelo
                # primeiro basename=="tmux" cortava no valor da opção,
                # jogando fora o -- e o tmux reais. A fronteira certa é a
                # mesma que decide onde o comando filho começa (rodada 6,
                # achado do cwd acima): só ali faz sentido perguntar "esse
                # comando já é tmux?".
                boundary = child_command_start(argv)
                if boundary is not None and Path(argv[boundary]).name == "tmux":
                    result["argv"] = argv[:boundary] + ["tmux", "new", "-A", "-s", session]
                    result["tmux_session"] = session
                elif boundary is None:
                    # Sem comando filho nenhum (o caso .desktop, foot puro):
                    # nada para confundir com o tmux, acrescenta com --.
                    result["argv"] = argv + ["--", "tmux", "new", "-A", "-s", session]
                    result["tmux_session"] = session
                # Um comando filho que não é tmux (boundary aponta pra outra
                # coisa) não é tocado: tmux_session() só devolve uma sessão
                # quando há um cliente tmux de verdade na árvore, mas isso não
                # prova que o argv resolvido REFLETE esse cliente (um
                # wrapper como `sh -c 'tmux new'` é o caso -- registrado no
                # plano, não vale código para algo tão raro). Deixar como
                # está é mais seguro que reescrever um comando que pode não
                # ser tmux de jeito nenhum.
                if result.get("tmux_session") and session_path:
                    # A cwd para o painel e uma queda-de-pau se o reattach em
                    # si falhar -- replay.py já sabe inserir isto antes de um
                    # `--`, exatamente o caso que seu próprio comentário cita.
                    result["cwd"] = session_path

    if resolved_bin == "ghostty" and result.get("argv"):
        result["argv"] = ghostty_argv(result["argv"], result.get("cwd"))

    return result


def command(result: dict) -> str | None:
    """The resolved argv as one shell-safe string, for exec_cmd."""
    if not result.get("argv"):
        return None
    return " ".join(shlex.quote(a) for a in result["argv"])
