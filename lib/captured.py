#!/usr/bin/env python3
"""Turn the title sidecar into what the panel needs to show.

Adds two things the raw sidecar does not carry:

  app          a name a person recognises. "md.obsidian.Obsidian" is precise and
               unreadable; the class stays available for anyone who wants it.
  resolvable   whether this window can actually be brought back.

`resolvable` is answered from the toml the restore will actually read: a window
comes back if it carries a launch_cmd, because that is what replay.py relaunches
from. An earlier version answered from the .desktop index, which is what the
resolver would use if the resolver were driving the restore -- it is not, so the
panel was promising in the name of something else. A panel that says a window
will come back when it will not is the failure this project exists to avoid.
"""

import json
import shlex
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import resolve as R  # noqa: E402
from safe_fs import read_capped_path  # noqa: E402

# Este é o script que monta o que o painel de fato mostra -- achado da
# revisão de segurança do marketplace (issue #6243): sem teto, um toml ou
# sidecar corrompido/gigante seria lido inteiro pra memória antes de o parse
# falhar. Importa read_capped_path de lib/safe_fs.py em vez de duplicar a
# função -- achado omasession-16 (rev-2): a constante já tinha virado um
# import na rodada 14, mas a função que a usa continuava copiada, idêntica,
# aqui e em lib/replay.py. OSError já é o que os dois chamadores abaixo
# tratam como "não dá pra usar isto".
def _read_capped(path: Path) -> str:
    return read_capped_path(path).decode()


# Names worth spelling out. Everything else is derived from the class, which is
# better than nothing and never claims more than it knows.
# O replay deixa estes restaurarem as próprias janelas e abas (DESIGN.md §5),
# então a linha de detalhe pode dizer isso sem inventar nada.
BROWSER_CLASSES = {"chromium", "google-chrome", "brave-browser",
                   "vivaldi-stable", "helium", "firefox", "microsoft-edge"}

FRIENDLY = {
    "foot": "Foot", "Alacritty": "Alacritty", "kitty": "Kitty",
    "com.mitchellh.ghostty": "Ghostty",
    "chromium": "Chromium", "google-chrome": "Google Chrome",
    "brave-browser": "Brave", "firefox": "Firefox", "vivaldi-stable": "Vivaldi",
    "helium": "Helium",
    "org.gnome.Nautilus": "Files", "md.obsidian.Obsidian": "Obsidian",
    "code": "VS Code", "org.telegram.desktop": "Telegram",
}


_DESKTOP_INDEX: dict | None = None


def friendly(klass: str) -> str:
    if klass in FRIENDLY:
        return FRIENDLY[klass]
    # A browser app window ("brave-x.com__-Profile_4") is named for its site,
    # not for the tail of its class ("Com Profile 4").
    global _DESKTOP_INDEX
    if R.APP_WINDOW.match(klass):
        if _DESKTOP_INDEX is None:
            _DESKTOP_INDEX = R.desktop_index()
        label = R.app_window_label(klass, _DESKTOP_INDEX)
        if label:
            return label
    tail = klass.split(".")[-1].replace("-", " ").replace("_", " ")
    return " ".join(w[:1].upper() + w[1:] for w in tail.split() if w) or klass


def resolvable_map(toml_path: Path) -> dict[tuple[str, object], int]:
    """How many windows of each (class, workspace) the replay can relaunch.

    The promise has to come from what the RESTORE uses, not from what this
    module happens to know. replay.py relaunches from `launch_cmd` in the toml
    and skips a window without one ("no launch_cmd, skipped"); the .desktop
    index is what the resolver would offer if it were driving, and it is not.
    Answering from the index made the panel promise in the name of something
    that does not do the restoring -- a window marked "Ready" that never comes
    back is worse than promising nothing.
    """
    counts: dict[tuple[str, object], int] = {}
    try:
        doc = tomllib.loads(_read_capped(toml_path))
    except (OSError, tomllib.TOMLDecodeError):
        return counts
    for w in doc.get("window", []):
        if not w.get("launch_cmd"):
            continue
        key = (w.get("app_id", ""), str(w.get("workspace", "")))
        counts[key] = counts.get(key, 0) + 1
    return counts


def program_map(toml_path: Path) -> dict[tuple[str, str], list[str]]:
    """Per (class, workspace): the program each saved terminal relaunches in
    itself ("btop" for `ghostty -e btop`), in file order."""
    found: dict[tuple[str, str], list[str]] = {}
    try:
        windows = tomllib.loads(_read_capped(toml_path)).get("window", [])
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        return found
    for w in windows:
        program = terminal_program(w.get("launch_cmd"))
        if program:
            found.setdefault((w.get("app_id", ""), str(w.get("workspace", ""))), []).append(program)
    return found


def terminal_program(cmd: object) -> str | None:
    """The program a saved terminal launch runs ("btop" for `ghostty -e btop`);
    None when it runs none, or the flag ends the command."""
    if not isinstance(cmd, str):
        return None
    for flag in (" -e ", " -- "):
        if flag in cmd:
            rest = cmd.split(flag, 1)[1]
            try:
                words = shlex.split(rest)
            except ValueError:
                words = rest.split()
            # A program relaunched through the shell (resolve.in_shell) is
            # named for the program, not the shell.
            tail = f"; exec {words[0]}" if words else ""
            if (len(words) == 3 and words[0] in R.WRAP_SHELLS and words[1] == "-ic"
                    and words[2].endswith(tail)):
                script = words[2][:-len(tail)]
                try:
                    words = shlex.split(script)
                except ValueError:
                    words = script.split()
            return Path(words[0].strip("'\"")).name or None if words else None
    return None


def main() -> int:
    path = Path(sys.argv[1])
    toml_path = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    try:
        windows = json.loads(_read_capped(path)).get("windows", [])
    except (OSError, json.JSONDecodeError):
        json.dump([], sys.stdout)
        return 0

    # Sem o toml não há como saber o que o restore fará, e inventar um "Ready"
    # seria o defeito que este arquivo existe para evitar.
    counts = resolvable_map(toml_path) if toml_path else {}
    remaining = dict(counts)
    programs = program_map(toml_path) if toml_path else {}

    out = []
    for w in windows:
        klass = w.get("class", "")
        key = (klass, str(w.get("workspace", "")))
        left = remaining.get(key, 0)
        resolvable = left > 0
        if resolvable:
            remaining[key] = left - 1

        detail = w.get("cwd") or ""
        if not detail and klass in BROWSER_CLASSES:
            detail = "tabs restored by the browser"
        # A terminal saved with its program (`ghostty -e btop`) comes back
        # running it; where its shell was is beside the point.
        program = (programs.get(key) or [None]).pop(0) if programs.get(key) else None
        if program:
            detail = "runs " + program

        out.append({
            "ws": w.get("workspace"),
            "mon": w.get("monitorName") or ("Monitor %s" % w.get("monitor", "?")),
            "cls": klass,
            "app": friendly(klass),
            "title": w.get("title", ""),
            "resolvable": resolvable,
            "detail": detail,
            "warn": ("" if w.get("cwd") or program or not w.get("cwdNote")
                     else "directory not recoverable"),
        })
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
