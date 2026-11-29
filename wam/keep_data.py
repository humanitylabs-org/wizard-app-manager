"""Removing an app keeps its data (#1137; wizard-os docs/ARCHITECTURE.md: "User data outlives apps. Uninstalling
an app keeps its data.").

Runtipi's lifecycle uninstall ends with `deleteAppDataDir`, which removes `app-data/<store>/<id>` with everything in
it. Its install keeps an existing `app-data/<store>/<id>/data` (`copyDataDir` returns early), so data that is still
there after the uninstall is the app's earlier data again on a reinstall.

`wam uninstall` (cli.uninstall: also the App Manager API and the Store's Remove) therefore moves the app's `data/`
folder aside on the same disk right before Runtipi's uninstall and puts it back at `app-data/<store>/<id>/data` once
Runtipi has finished (removed or stopped). Only `wam uninstall <id> --delete-data` deletes it. Renames and
restore/undo call Runtipi's uninstall directly and are unchanged.

Files there belong to root or to the app's own user, so every step runs as root through the runtipi container
(app_rename._sh), like renames. If Runtipi is still uninstalling when the wait ends, the folder stays aside
(`<app-data>/.wam-kept-data/<store>/<id>`): it must not go back while Runtipi may still delete the app's folder.
The next `wam install` or `wam uninstall` of that app puts it back first.
"""
from __future__ import annotations

import re

ASIDE = ".wam-kept-data"
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
# Runtipi states after which its uninstall can no longer touch the app's folder: gone, or failed back to an app.
SETTLED = {"missing", "running", "stopped"}


class KeepError(RuntimeError):
    pass


def paths(store: str, app_id: str) -> tuple[str, str]:
    """(the app's data folder, where it waits during the uninstall), inside the runtipi container."""
    from . import app_rename
    if not ID.fullmatch(app_id) or not ID.fullmatch(store):
        raise KeepError(f"bad app id {app_id!r}")
    base = app_rename.app_data_dir()
    return f"{base}/{store}/{app_id}/data", f"{base}/{ASIDE}/{store}/{app_id}"


def _run(script: str, *args: str) -> str:
    from . import app_rename
    p = app_rename._sh(script, *args)
    if p.returncode:
        raise KeepError((p.stderr or p.stdout or b"").decode(errors="replace").strip()[:300] or f"exit {p.returncode}")
    return (p.stdout or b"").decode(errors="replace").strip()


def put_aside(store: str, app_id: str) -> bool:
    """Move the data folder aside. False when the app has none. Refuses when an earlier copy still waits aside and
    the app has data too: neither is overwritten."""
    src, aside = paths(store, app_id)
    out = _run('set -eu; src="$1"; aside="$2"\n'
               '[ ! -L "$src" ] || { echo "$src is a link" >&2; exit 4; }\n'
               '[ -e "$src" ] || { echo none; exit 0; }\n'
               '[ ! -e "$aside" ] || { echo "$aside already holds earlier data of this app" >&2; exit 5; }\n'
               'mkdir -p "$(dirname "$aside")"; mv "$src" "$aside"; echo moved', src, aside)
    return out.endswith("moved")


def put_back(store: str, app_id: str) -> bool:
    """Move a waiting data folder back to `app-data/<store>/<id>/data`. False when nothing waits. Refuses when the
    app has a data folder again (nothing is merged or overwritten)."""
    src, aside = paths(store, app_id)
    out = _run('set -eu; src="$1"; aside="$2"\n'
               '[ -e "$aside" ] || { echo none; exit 0; }\n'
               '[ ! -e "$src" ] || { echo "$src exists; earlier data kept at $aside" >&2; exit 5; }\n'
               'd=$(dirname "$src"); [ ! -L "$d" ] || exit 4; mkdir -p "$d"; mv "$aside" "$src"\n'
               'rmdir "$(dirname "$aside")" "$(dirname "$(dirname "$aside")")" 2>/dev/null || true; echo moved',
               src, aside)
    return out.endswith("moved")


def waiting(store: str, app_id: str) -> bool:
    _, aside = paths(store, app_id)
    return _run('[ -e "$1" ] && echo yes || echo no', aside) == "yes"


def drop_aside(store: str, app_id: str) -> None:
    """`--delete-data`: an earlier copy that still waits aside is this app's data too."""
    _, aside = paths(store, app_id)
    _run('set -eu; rm -rf "$1"; rmdir "$(dirname "$1")" "$(dirname "$(dirname "$1")")" 2>/dev/null || true', aside)


def drop_retained(store: str, app_id: str) -> None:
    """`--delete-data` for an app that is no longer installed: the data an earlier uninstall kept at
    `app-data/<store>/<id>`. The caller has confirmed with Runtipi that the app is not installed."""
    src, _ = paths(store, app_id)
    _run('set -eu; d=$(dirname "$1"); [ ! -L "$d" ] || exit 4; rm -rf "$d"', src)
