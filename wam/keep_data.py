"""Removing an app keeps its data (#1137; wizard-os docs/ARCHITECTURE.md: "User data outlives apps. Uninstalling
an app keeps its data.").

Runtipi's lifecycle uninstall ends with `deleteAppDataDir`, which removes `app-data/<store>/<id>` with everything in
it. Its install keeps an existing `app-data/<store>/<id>/data` (`copyDataDir` returns early), so data that is still
there after the uninstall is the app's earlier data again on a reinstall.

An app's data lives in two folders there (#1404): `data/` and `volumes/` (the fork's storage step binds each named
volume of the recipe to `volumes/<name>`, DECISIONS #79/#80, and its install reuses one that exists).

`wam uninstall` (cli.uninstall: also the App Manager API and the Store's Remove) therefore moves both folders aside on
the same disk right before Runtipi's uninstall (all or nothing) and puts them back in `app-data/<store>/<id>/` once
Runtipi has finished (removed or stopped). Only `wam uninstall <id> --delete-data` deletes them. Renames and
restore/undo call Runtipi's uninstall directly and are unchanged.

Files there belong to root or to the app's own user, so every step runs as root through the runtipi container
(app_rename._sh), like renames. If Runtipi is still uninstalling when the wait ends, the folders stay aside
(`<app-data>/.wam-kept-data/<store>/<id>` and `<app-data>/.wam-kept-volumes/<store>/<id>`): they must not go back
while Runtipi may still delete the app's folder.
The next `wam install` or `wam uninstall` of that app puts them back first.
"""
from __future__ import annotations

import re

ASIDE = ".wam-kept-data"
# Each kept folder and the folder it waits in. volumes/ waits in its own one, so a data/ folder an older App Manager
# left aside (the folder itself at ASIDE/<store>/<id>) still comes back the same way.
KEPT = (("data", ASIDE), ("volumes", ".wam-kept-volumes"))
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
# Runtipi states after which its uninstall can no longer touch the app's folder: gone, or failed back to an app.
SETTLED = {"missing", "running", "stopped"}


class KeepError(RuntimeError):
    pass


def pairs(store: str, app_id: str) -> list[tuple[str, str]]:
    """[(a folder the app's data lives in, where it waits during the uninstall)] inside the runtipi container."""
    from . import app_rename
    if not ID.fullmatch(app_id) or not ID.fullmatch(store):
        raise KeepError(f"bad app id {app_id!r}")
    base = app_rename.app_data_dir()
    return [(f"{base}/{store}/{app_id}/{name}", f"{base}/{aside}/{store}/{app_id}") for name, aside in KEPT]


def paths(store: str, app_id: str) -> tuple[str, str]:
    """(the app's data/ folder, where it waits during the uninstall)."""
    return pairs(store, app_id)[0]


def where(store: str, app_id: str) -> str:
    """Where the folders wait, for notes to the owner."""
    return " and ".join(f"app-data/{aside}/{store}/{app_id}" for _, aside in KEPT)


def _run(script: str, *args: str) -> str:
    from . import app_rename
    p = app_rename._sh(script, *args)
    if p.returncode:
        raise KeepError((p.stderr or p.stdout or b"").decode(errors="replace").strip()[:300] or f"exit {p.returncode}")
    return (p.stdout or b"").decode(errors="replace").strip()


def _flat(moves: list[tuple[str, str]]) -> list[str]:
    return [p for m in moves for p in m]


# Moves `$1` to `$2` when `$1` exists; never onto something that exists.
_MOVE = ('set -eu; a="$1"; b="$2"\n[ -e "$a" ] || { echo none; exit 0; }\n'
         '[ ! -e "$b" ] || { echo "$b exists" >&2; exit 5; }\n'
         'd=$(dirname "$b"); [ ! -L "$d" ] || exit 4; mkdir -p "$d"; mv "$a" "$b"; echo moved')


def _move_all(moves: list[tuple[str, str]], check: str) -> bool:
    """Run `check` over all (from, to) pairs first (it refuses before anything moves), then move each; a move that
    fails puts the ones before it back, so the folders are all moved or all where they were. True when any moved."""
    _run("set -eu\nwhile [ $# -gt 0 ]; do a=\"$1\"; b=\"$2\"; shift 2\n" + check + "\ndone", *_flat(moves))
    done: list[tuple[str, str]] = []
    try:
        for a, b in moves:
            if _run(_MOVE, a, b).endswith("moved"):
                done.append((a, b))
    except KeepError:
        for a, b in reversed(done):
            _run(_MOVE, b, a)
        raise
    return bool(done)


def _tidy(asides: list[str]) -> None:
    """Remove the emptied <aside>/<store> folders."""
    _run('for a in "$@"; do d=$(dirname "$a"); rmdir "$d" "$(dirname "$d")" 2>/dev/null || true; done', *asides)


def put_aside(store: str, app_id: str) -> bool:
    """Move data/ and volumes/ aside. False when the app has neither. Refuses (moving nothing) when an earlier copy of
    a folder still waits aside and the app has that folder too: neither is overwritten."""
    return _move_all(pairs(store, app_id),
                     '[ ! -L "$a" ] || { echo "$a is a link" >&2; exit 4; }\n'
                     '[ ! -e "$a" ] || [ ! -e "$b" ] || '
                     '{ echo "$b already holds earlier data of this app" >&2; exit 5; }')


def put_back(store: str, app_id: str) -> bool:
    """Move waiting folders back into `app-data/<store>/<id>/`. False when nothing waits. Refuses (moving nothing) when
    the app has such a folder again (nothing is merged or overwritten)."""
    ps = pairs(store, app_id)
    moved = _move_all([(b, a) for a, b in ps],
                      '[ ! -e "$a" ] || [ ! -e "$b" ] || { echo "$b exists; earlier data kept at $a" >&2; exit 5; }\n'
                      '[ ! -e "$a" ] || [ ! -L "$(dirname "$b")" ] || exit 4')
    if moved:
        _tidy([b for _, b in ps])
    return moved


def waiting(store: str, app_id: str) -> bool:
    asides = [b for _, b in pairs(store, app_id)]
    return _run('for a in "$@"; do [ ! -e "$a" ] || { echo yes; exit 0; }; done; echo no', *asides) == "yes"


def drop_aside(store: str, app_id: str) -> None:
    """`--delete-data`: earlier copies that still wait aside are this app's data too."""
    asides = [b for _, b in pairs(store, app_id)]
    _run('set -eu; rm -rf "$@"', *asides)
    _tidy(asides)


def drop_retained(store: str, app_id: str) -> None:
    """`--delete-data` for an app that is no longer installed: the data an earlier uninstall kept at
    `app-data/<store>/<id>`. The caller has confirmed with Runtipi that the app is not installed."""
    src, _ = paths(store, app_id)
    _run('set -eu; d=$(dirname "$1"); [ ! -L "$d" ] || exit 4; rm -rf "$d"', src)
