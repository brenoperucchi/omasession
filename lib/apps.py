#!/usr/bin/env python3
"""Registry of the apps OmaSession knows how to restore.

One ordered list, shared by the replay filter, the browser repair skip list,
`omasession config set restoreExcludedApps`, `restore-app <id>` and the
`apps` array of `status --json`. Browser ids equal the keys of
replay.BROWSERS (test/apps-cases.py fails if they drift).

CLI (used by bin/omasession):
  apps.py ids                    comma list of every id, registry order
  apps.py normalize <csv>        validated, deduped csv; exit 2 on unknown ids
  apps.py excluded               raw config.json on stdin -> effective csv
  apps.py primary <id>           Hyprland class used for `replay.py --app`
  apps.py browsers <csv>         the browser ids found in <csv>
"""
from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class App:
    id: str
    label: str
    kind: str  # "browser" | "terminal" | "editor"
    classes: frozenset
    binaries: tuple
    primary: str  # class handed to `replay.py --app`


def _app(id_, label, kind, classes, binaries):
    return App(id_, label, kind, frozenset(classes), tuple(binaries), classes[0])


APPS = (
    _app("google-chrome", "Chrome", "browser", ("google-chrome",),
         ("google-chrome-stable", "google-chrome")),
    _app("chromium", "Chromium", "browser", ("chromium",), ("chromium",)),
    _app("brave-browser", "Brave", "browser", ("brave-browser",),
         ("brave", "brave-browser")),
    _app("vivaldi-stable", "Vivaldi", "browser", ("vivaldi-stable",),
         ("vivaldi-stable", "vivaldi")),
    _app("helium", "Helium", "browser", ("helium",), ("helium-browser",)),
    _app("ghostty", "Ghostty", "terminal",
         ("com.mitchellh.ghostty", "ghostty"), ("ghostty",)),
    _app("zed", "Zed", "editor", ("dev.zed.Zed",), ("zed", "zeditor", "zed-editor")),
)
BY_ID = {a.id: a for a in APPS}
IDS = tuple(a.id for a in APPS)


def split_csv(value) -> list[str]:
    if not isinstance(value, str):
        return []
    return [p.strip() for p in value.split(",") if p.strip()]


def parse_ids(value) -> list[str]:
    """Known ids of a csv, deduped, in registry order. Unknown ids dropped."""
    wanted = set(split_csv(value))
    return [i for i in IDS if i in wanted]


def validate_csv(value: str) -> str:
    """Normalized csv for `config set`; ValueError lists the valid ids."""
    parts = split_csv(value)
    unknown = [p for p in parts if p not in BY_ID]
    if unknown:
        raise ValueError(f"unknown app id(s): {', '.join(unknown)} "
                         f"(valid: {', '.join(IDS)})")
    return ",".join(parse_ids(value))


def excluded_from_config(config) -> list[str]:
    """restoreExcludedApps wins when present (even ""); else legacy
    appRestoreGhostty=false excludes ghostty."""
    if not isinstance(config, dict):
        return []
    raw = config.get("restoreExcludedApps")
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        raw = ",".join(raw)  # a hand-edited JSON array of ids
    if isinstance(raw, str):
        return parse_ids(raw)
    # Absent or any other type (number, object...): treated as not set, so the
    # legacy appRestoreGhostty switch still applies.
    if config.get("appRestoreGhostty") in (False, "false"):
        return ["ghostty"]
    return []


def excluded_classes(ids) -> set:
    out = set()
    for i in ids:
        if i in BY_ID:
            out |= BY_ID[i].classes
    return out


def app_for_class(app_id: str):
    for a in APPS:
        if app_id in a.classes:
            return a
    return None


def installed(app: App) -> bool:
    return any(shutil.which(b) for b in app.binaries)


def status_apps(counts: dict, excluded) -> list[dict]:
    ex = set(excluded)
    return [{
        "id": a.id, "label": a.label, "kind": a.kind,
        "installed": installed(a),
        "captured": any(counts.get(c, 0) > 0 for c in a.classes),
        "restoreEnabled": a.id not in ex,
    } for a in APPS]


def main(argv) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "ids":
        print(",".join(IDS))
    elif cmd == "normalize":
        try:
            print(validate_csv(argv[2] if len(argv) > 2 else ""))
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    elif cmd == "excluded":
        # Bytes, not text: a NUL or invalid UTF-8 is damage, not a default.
        data = sys.stdin.buffer.read()
        if not data.strip():
            print("config.json is empty", file=sys.stderr)
            return 2
        def _no_constant(name):
            # NaN and Infinity are not JSON; Python's parser takes them anyway.
            raise ValueError(name)
        try:
            config = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
        except ValueError:  # includes UnicodeDecodeError
            print("config.json is not valid JSON", file=sys.stderr)
            return 2
        if not isinstance(config, dict):
            print("config.json is not a JSON object", file=sys.stderr)
            return 2
        print(",".join(excluded_from_config(config)))
    elif cmd == "primary":
        app = BY_ID.get(argv[2]) if len(argv) > 2 else None
        if not app:
            return 2
        print(app.primary)
    elif cmd == "browsers":
        print(",".join(i for i in parse_ids(argv[2] if len(argv) > 2 else "")
                       if BY_ID[i].kind == "browser"))
    else:
        print("usage: apps.py ids|normalize|excluded|primary|browsers", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
