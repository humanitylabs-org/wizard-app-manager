"""Move an existing box between the App Manager (the Runtipi fork) and stock Runtipi, both ways (wizard-os#822).

Off unless asked: the installer runs this only when WIZARD_STOCK_RUNTIPI=1 meets a box that runs the App Manager
(to stock), or WIZARD_STOCK_RUNTIPI=0 meets a box that runs stock Runtipi (back to the fork). Every other run of the
installer changes nothing here.

What differs between the two, and what a move changes (nothing else is touched: app data, grants, the network
overrides and app-data folders stay exactly where they are, because the generated stock store keeps the fork's
storage layout, DECISIONS #79/#80):
  1. the runtipi image (user-config/tipi-compose.yml: the App Manager image and its release-index sidecar);
  2. the `wizardapps` store: the App Index (fork) or the generated git store (stock, wizard-app-store `stock`);
  3. each installed app's folder (apps/wizardapps/<id>): the fork compiles storage, grants mounts and source
     packaging every time it starts an app; stock Runtipi needs the store's compiled copy, or an app restart would
     start on empty Docker volumes. Data stays in app-data/.
  4. file shares: the fork mounts them itself; on stock wam writes them into the app's user-config override.

To stock (`check`, then `to-stock` while the App Manager still runs, then `finish` once stock Runtipi runs):
  - carries the owner's own apps (built on this box, or from their own repo: never in the stock store) along in this
    box's copy of the store (wam/stock_private.py, #1922);
  - refuses before changing anything when another installed app is not in the stock store, when one of the owner's own
    can't be carried, or when the store would move the Hermes engine (hermes-agent at another commit than the box
    runs: that pin is James's);
  - keeps a copy of every app folder, the fork's store folder and the image override, and records each app's version, so
    the way back restores exactly what ran;
  - after the swap, puts the store's copy in each app folder and restarts the running ones;
  - from the first change until those restarts are done, the stock-side connection check keeps its hands off (`busy`):
    stock Runtipi doesn't list an app that still has the App Manager's config.json, and an app that isn't listed
    lost the connections its owner approved (#1922).
Back to the fork (`to-fork` before the App Manager starts, then `settle` once it runs):
  - restores the saved folder of every app that was not updated on stock (an updated one keeps its newer folder,
    which the App Manager runs as it is), removes wam's share blocks (the fork mounts shares itself), puts the fork's
    store folder back, turns the stock switch off, and restarts the restored apps. While it swaps the folders, the
    stock-side watchers keep their hands off (`busy`): stock Runtipi still runs and would otherwise restart an app on
    the fork's raw folder, which it can't start. `settle` also starts every app that was running before the way back
    and isn't now, so an app is never left stopped by the move.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import runtipi_base, stock_private

STORE = "wizardapps"
STATE = "stock-move.json"                 # in the Wizard home: the last move and what it saved
SAVE_DIR = "state/wizard-stock-move"      # under the Runtipi root (mounted in the runtipi container): one folder per move
HERMES = "hermes-agent"
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MANAGER_MARK = "wizard-app-manager"
BUSY = "stock-move.busy"                  # in the Wizard home while a move, either way, has app folders to swap
BUSY_MAX = 3600                           # a marker left by a killed run stops counting after this many seconds


class MoveRefused(RuntimeError):
    """The move would lose something; nothing was changed."""


class MoveLater(MoveRefused):
    """Refused only because the box still runs an older Hermes engine than the release being installed, and that
    release's approved promotion moves it later in this same run: the installer asks again after that (#1918)."""


# ------------------------------------------------------------------ the box (real one: through Docker)

class Box:
    """Root-owned files and the database go through Runtipi's own containers, as the rest of wam does: wam runs as
    the box's owner, and Runtipi's folders hold root-owned files. Paths are relative to the Runtipi root (/data in
    the runtipi container)."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def _docker(self) -> list[str]:
        from .agent_link import _docker
        return _docker()

    def psql(self, sql: str) -> str:
        p = subprocess.run(self._docker() + ["exec", "-i", "runtipi-db", "psql", "-U", "tipi", "-d", "tipi", "-Atq",
                                             "-v", "ON_ERROR_STOP=1"], input=sql, capture_output=True, text=True,
                           timeout=120)
        if p.returncode:
            raise RuntimeError(f"database: {(p.stderr or p.stdout).strip()[:200]}")
        return p.stdout

    def sh(self, script: str, *args: str, stdin: bytes | None = None) -> None:
        from .app_rename import _ok, _sh
        _ok(_sh(script, *args, stdin=stdin), script.split(";")[0][:60])

    def data(self, rel: str) -> str:
        return "/data/" + rel.strip("/")

    def read(self, rel: str) -> str | None:
        from .app_rename import rt_read
        try:
            b = rt_read(self.data(rel))
        except Exception:  # noqa: BLE001 - unreadable = unknown
            return None
        return b.decode(errors="replace") if b is not None else None

    def put_tree(self, local: Path, rel: str) -> None:
        """Copy a folder of the owner's into Runtipi's root as root, unless `rel` already exists (a tar stream into
        the runtipi container; built beside the target and renamed into place)."""
        from .app_rename import _ok, _sh
        _ok(_sh('[ ! -e "$1" ] || exit 0; rm -rf "$1.wam-new"; mkdir -p "$1.wam-new" && tar -xf - -C "$1.wam-new" && '
                'mv "$1.wam-new" "$1"', self.data(rel), stdin=_tar(local)), f"copy the stock store into {rel}")


def _tar(folder: Path) -> bytes:
    return subprocess.run(["tar", "-C", str(folder), "-cf", "-", "."], capture_output=True, timeout=600,
                          check=True).stdout


def _q(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def installed(box) -> list[dict]:
    """Every app Runtipi has installed: {id, store, version, status}."""
    out = []
    for line in box.psql("SELECT app_name, app_store_slug, version, status FROM app ORDER BY app_name;").splitlines():
        parts = line.split("|")
        if len(parts) != 4 or not ID.fullmatch(parts[0]):
            continue
        try:
            v = int(parts[2])
        except ValueError:
            v = 0
        out.append({"id": parts[0], "store": parts[1], "version": v, "status": parts[3]})
    return out


def _read(p: Path) -> str | None:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _commit(folder: Path) -> str:
    return (_read(folder / ".wizard-commit") or "").strip()


def _tipi(folder: Path) -> int | None:
    try:
        v = json.loads(_read(folder / "config.json") or "").get("tipi_version")
        return int(v)
    except (ValueError, TypeError, AttributeError):
        return None


STOCK_BASE = "v4.12."                      # the Runtipi release the stock store is generated and tried for


def fork_box(root: Path) -> bool:
    """The App Manager image is what Runtipi runs (the installer's image override names it)."""
    return MANAGER_MARK in (_read(Path(root) / "user-config" / "tipi-compose.yml") or "")


# ------------------------------------------------------------------ the plan (pure)

def plan(root: Path, store_dir: Path, apps: list[dict], read=None) -> dict:
    """What a move to the stock store would do with each installed Wizard app, or why it can't.
    {ok, move: [{id, version, store_version, commit, store_commit, private?}], missing: {id: why}, blocked: {id: why},
    other_stores: {store: [ids]}, hermes: reason|None}. `private`: the owner's own app, carried along (#1922);
    `missing`: a store app the stock store lacks; `blocked`: the owner's own app that can't be carried, or one whose
    id is another app in the stock store (stock_private.sort)."""
    root, store_dir = Path(root), Path(store_dir)
    move, hermes = [], None
    missing: dict[str, str] = {}
    blocked: dict[str, str] = {}
    others: dict[str, list[str]] = {}
    for a in apps:
        if a["store"] != STORE:            # another git store: stock Runtipi reads it as it is
            others.setdefault(a["store"], []).append(a["id"])
            continue
        src, live = store_dir / "apps" / a["id"], root / "apps" / STORE / a["id"]
        here, mine = _commit(live), stock_private.source(live)
        if read and not (here and mine):   # a root-only folder: read it as root through the runtipi container
            here = here or (read(f"apps/{STORE}/{a['id']}/.wizard-commit") or "").strip()
            mine = mine or stock_private.parsed(read(f"apps/{STORE}/{a['id']}/.wizard-source"))
        in_store = (src / "config.json").is_file()
        there = _commit(src)
        kind, why = stock_private.sort(a["id"], mine, stock_private.source(src) if in_store else None, here, there)
        if kind == "missing":
            missing[a["id"]] = why
        elif kind == "own":
            why = stock_private.refusal(root, a) or ""
            if not why:
                move.append({"id": a["id"], "version": a["version"], "store_version": _tipi(live), "commit": here,
                             "store_commit": here, "status": a["status"], "private": True})
        if kind in ("own", "conflict") and why:
            blocked[a["id"]] = why
        if kind != "store":
            continue
        if a["id"] == HERMES and not here:
            hermes = ("the Hermes engine's installed commit can't be read, so the move can't show it keeps the "
                      "engine where it is")
        elif a["id"] == HERMES and not there:
            hermes = ("the stock store's Hermes engine names no commit, so the move can't show it keeps the "
                      "engine where it is")
        elif a["id"] == HERMES and here != there:
            hermes = (f"the stock store carries the Hermes engine at {there[:12]}, this box runs {here[:12]}; "
                      "moving it would move the engine (James's call), so the box stays as it is")
        move.append({"id": a["id"], "version": a["version"], "store_version": _tipi(src) or a["version"],
                     "commit": here, "store_commit": there, "status": a["status"]})
    return {"ok": not (missing or blocked or hermes), "move": move, "missing": missing, "blocked": blocked,
            "other_stores": others, "hermes": hermes}


def refusal(p: dict) -> str | None:
    if p["ok"]:
        return None
    why = []
    if p["missing"]:
        why.append("not in the stock Wizard store: " + ", ".join(f"{i} ({w})" for i, w in p["missing"].items()))
    if p["blocked"]:
        why.append("can't come along: " + ", ".join(f"{i} ({w})" for i, w in p["blocked"].items()))
    if p["hermes"]:
        why.append(p["hermes"])
    return "; ".join(why)


# ------------------------------------------------------------------ the store clone

def split_store_url(url: str) -> tuple[str, str | None]:
    """Runtipi's own reading of a store URL: https://github.com/<o>/<r>/tree/<branch> = repo + branch."""
    m = re.match(r"^(https?://[^/]+/[^/]+/[^/]+?)(?:\.git)?/tree/(.+)$", url.strip())
    if m:
        return m.group(1), m.group(2)
    return url.strip(), None


def clone_store(url: str, dest: Path) -> Path:
    repo, branch = split_store_url(url)
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone", "-q", "--depth", "1", "--single-branch"] + (["--branch", branch] if branch else []) \
        + [repo, str(dest)]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if p.returncode:
        raise MoveRefused(f"could not download the stock Wizard store ({url}): {(p.stderr or p.stdout).strip()[:200]}")
    return dest


# ------------------------------------------------------------------ state

def _state_path(home: Path) -> Path:
    return Path(home) / STATE


def read_state(home: Path) -> dict:
    try:
        doc = json.loads(_state_path(home).read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(home: Path, doc: dict) -> None:
    p = _state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, p)


# ------------------------------------------------------------------ the image override

def strip_manager(path: Path, stamp: str | None = None) -> bool:
    """Take the App Manager out of user-config/tipi-compose.yml (its image on `runtipi`, the release-index env and
    sidecar); everything else (box-only proxy ports, owner lines) stays. True when the file changed."""
    from .network import dump_yaml, load_yaml
    path = Path(path)
    text = _read(path)
    if text is None:
        return False
    doc = load_yaml(text) or {}
    svcs: dict = doc.get("services") if isinstance(doc.get("services"), dict) else {}  # type: ignore[assignment]
    side = svcs.get("wizard-release-index")
    if isinstance(side, dict) and side.get("x-wizard-release-pins"):
        svcs.pop("wizard-release-index")
    m = svcs.get("runtipi")
    if isinstance(m, dict):
        if MANAGER_MARK in str(m.get("image") or ""):
            m.pop("image", None)
            m.pop("pull_policy", None)
        env = m.get("environment")
        if isinstance(env, dict) and str(env.get("WIZARD_INDEX_URL") or "").startswith("http://wizard-release-index"):
            env.pop("WIZARD_INDEX_URL")
            if not env:
                m.pop("environment")
        elif isinstance(env, list):
            env[:] = [e for e in env if not str(e).startswith("WIZARD_INDEX_URL=http://wizard-release-index")]
            if not env:
                m.pop("environment")
        if not m:
            svcs.pop("runtipi")
    if not svcs:
        doc["services"] = {}
    out = dump_yaml(doc)
    if out == text:
        return False
    path.with_name(path.name + f".fork-{stamp or time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}").write_text(text)
    path.write_text(out)
    return True


# ------------------------------------------------------------------ to stock

def _release_moves_hermes_to(commit: str) -> bool:
    """The release being installed pins the engine at `commit` as an approved promotion (James's lock), so the
    ordinary update step (`release_updates`) brings this box there. The move itself never does."""
    from .hermes_promotion import promotion
    from .release_pins import load
    try:
        doc = load()
        pin = ((doc.get("default_apps") or {}).get("agent") or {}).get("commit")
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        return False
    return bool(commit and pin == commit and promotion(doc))


def _base_refusal(root: Path, base: str | None) -> str | None:
    if not (base and runtipi_base.due(root, base)):
        base = runtipi_base.installed(root)
    if base.startswith(STOCK_BASE):
        return None
    return (f"its Runtipi base is {base or 'unknown'}, and the stock Wizard store runs on Runtipi {STOCK_BASE}x "
            "(a WizardOS update brings an older base there)")


def preflight(root: Path, home: Path, box, url: str, stamp: str, base: str | None = None) -> dict:
    """What a move would do with each installed app, by the store it is installed from. Changes nothing, refuses
    nothing, and only prints: the list of apps stays on this box."""
    clone = Path(home) / f"stock-move-store-{stamp}"
    try:
        clone_store(url, clone)
        p = plan(root, clone, installed(box), read=getattr(box, "read", None))
    finally:
        shutil.rmtree(clone, ignore_errors=True)
    why = [w for w in (_base_refusal(root, base), refusal(p)) if w]
    return {"ok": not why, "reason": "; ".join(why) or None,
            "in_stock_store": [m["id"] for m in p["move"] if not m.get("private")],
            "private": [m["id"] for m in p["move"] if m.get("private")],
            "private_blocked": p["blocked"], "missing": p["missing"], "other_stores": p["other_stores"]}


def check(root: Path, home: Path, box, url: str, stamp: str, base: str | None = None) -> tuple[dict, Path]:
    """Download the stock store into the Wizard home (the owner's own folder: Runtipi's repos folder can be
    root-owned), compare it with what is installed and lay the owner's own apps into that download. Changes nothing
    on the box. `base`: the Runtipi release the installer brings the box to before the move (wam/runtipi_base.py),
    when it isn't there yet."""
    if why := _base_refusal(root, base):
        raise MoveRefused(f"this box stays on the App Manager: {why}")
    clone = Path(home) / f"stock-move-store-{stamp}"
    clone_store(url, clone)
    p = plan(root, clone, installed(box), read=getattr(box, "read", None))
    why = refusal(p)
    if why:
        later = not (p["missing"] or p["blocked"]) and _release_moves_hermes_to(_commit(clone / "apps" / HERMES))
        shutil.rmtree(clone, ignore_errors=True)
        raise (MoveLater if later else MoveRefused)(f"this box stays on the App Manager: {why}")
    try:
        for m in p["move"]:
            if m.get("private"):
                stock_private.carry(root, clone, m["id"])
    except (OSError, ValueError) as e:        # shutil.Error is an OSError, StockRecipeError a ValueError
        shutil.rmtree(clone, ignore_errors=True)
        raise MoveRefused(f"this box stays on the App Manager: {m['id']} can't come along ({str(e)[:200]})") from None
    return p, clone


def to_stock(root: Path, home: Path, box, url: str, stamp: str | None = None) -> dict:
    """While the App Manager still runs: save what the way back needs, point `wizardapps` at the stock store (its
    folder becomes the store clone) and take the App Manager image out of the override. The installer then starts
    Runtipi's own image and runs `finish`. The state is written before the first change and every step is skipped
    when already done, so a run that stopped half-way is finished by the next installer run (or undone by to-fork)."""
    root, home = Path(root), Path(home)
    state = read_state(home)
    if state.get("direction") == "to-stock" and state.get("phase") == "swapping":
        stamp = state["at"]                          # an earlier run stopped half-way: same saves, same steps
    else:
        state = {}
        stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    p, clone = check(root, home, box, url, stamp)
    # Saved where the runtipi container mounts it (Runtipi's state folder): /data itself is the container's own
    # filesystem, gone when the image changes.
    save = f"{SAVE_DIR}/{stamp}"
    fork_repo = f"{save}/repo"
    if not state:
        prev = (box.psql(f"SELECT url FROM app_store WHERE slug={_q(STORE)};").strip().splitlines() or [""])[0]
        state = {"direction": "to-stock", "phase": "swapping", "at": stamp, "store": url, "saved": save,
                 "fork_repo": fork_repo, "previous_url": prev, "apps": {m["id"]: m for m in p["move"]}}
    try:
        stock_private.keep_all(home, clone, [m["id"] for m in p["move"] if m.get("private")])
    except BaseException:                            # nothing changed yet
        shutil.rmtree(clone, ignore_errors=True)
        raise
    write_state(home, state)
    _hands_off(home, TO_STOCK)                       # until `finish` (or `undo`) is done
    try:
        box.sh('mkdir -p "$1" && if [ ! -d "$1/apps" ] && [ -d "$2" ]; then cp -a "$2" "$1/apps.wam-new" && '
               'mv "$1/apps.wam-new" "$1/apps"; fi', box.data(save), box.data(f"apps/{STORE}"))
        # The App Manager's own store folder (no .git: it is made from the index) goes to the saves; a folder that
        # already is the stock clone (an earlier half run) stays.
        box.sh('[ -d "$1" ] && [ ! -e "$1/.git" ] || exit 0; [ -e "$2" ] || { cp -a "$1" "$2.wam-new" && '
               'mv "$2.wam-new" "$2"; } && rm -rf "$1"', box.data(f"repos/{STORE}"), box.data(fork_repo))
        box.put_tree(clone, f"repos/{STORE}")
        box.psql(f"UPDATE app_store SET url={_q(url)}, hash=encode(sha256({_q(url)}::bytea),'hex'), enabled=true "
                 f"WHERE slug={_q(STORE)};")
        strip_manager(root / "user-config" / "tipi-compose.yml", stamp)
    except BaseException:
        # Put the App Manager's store back as it was, so the box keeps running as it did; the installer stops.
        try:
            undo(root, home, box)
        except Exception:  # noqa: BLE001 - the state stays `swapping`: the next installer run undoes it
            pass
        raise
    finally:
        shutil.rmtree(clone, ignore_errors=True)
    state["phase"] = "swapped"
    write_state(home, state)
    return state


def undo(root: Path, home: Path, box) -> dict:
    """Undo a move to stock that stopped before Runtipi's own image ran and the stock switch was recorded (state
    `swapping`, or `swapped` with no stock-runtipi.json): the App Manager's store folder, the store's URL and the
    image override come back; app folders were not touched yet (only `finish` does that). Idempotent."""
    root, home = Path(root), Path(home)
    state = read_state(home)
    if state.get("direction") != "to-stock" or state.get("phase") not in ("swapping", "swapped"):
        return {"undone": False}
    fork_repo = state.get("fork_repo")
    if fork_repo:
        box.sh('[ -d "$2" ] || exit 0; if [ -e "$1" ] && [ ! -e "$1/.git" ]; then exit 0; fi; rm -rf "$1" && '
               'cp -a "$2" "$1.wam-new" && mv "$1.wam-new" "$1"', box.data(f"repos/{STORE}"), box.data(fork_repo))
    prev = state.get("previous_url")
    if prev:
        box.psql(f"UPDATE app_store SET url={_q(prev)}, hash=encode(sha256({_q(prev)}::bytea),'hex') "
                 f"WHERE slug={_q(STORE)};")
    ovr = root / "user-config" / "tipi-compose.yml"
    saved = ovr.with_name(f"{ovr.name}.fork-{state.get('at')}")
    if saved.is_file() and MANAGER_MARK not in (_read(ovr) or ""):
        ovr.write_text(saved.read_text())
    stock_private.forget_all(home)
    state["phase"] = "undone"
    write_state(home, state)
    (home / BUSY).unlink(missing_ok=True)
    return {"undone": True}


def finish(root: Path, home: Path, box, restart=None, prepare=None) -> dict:
    """Stock Runtipi runs: each Wizard app's folder becomes the store's compiled copy (its data stays in app-data),
    its recorded version the store's, and the apps that were running are restarted on it. `prepare` writes what
    their overrides need on stock (file shares, one-shot jobs) before those restarts. Idempotent."""
    root, home = Path(root), Path(home)
    state = read_state(home)
    if state.get("direction") != "to-stock" or state.get("phase") not in ("swapped", "finishing"):
        return {"moved": [], "note": "nothing to finish"}
    _hands_off(home, TO_STOCK)
    try:
        return _finish(home, box, state, restart, prepare)
    finally:
        (home / BUSY).unlink(missing_ok=True)


def _finish(home: Path, box, state: dict, restart, prepare) -> dict:
    state["phase"] = "finishing"
    write_state(home, state)
    moved, failed, running = [], {}, []
    here = {a["id"] for a in installed(box) if a["store"] == STORE}      # not one uninstalled since the move began
    for app_id, m in sorted((i, m) for i, m in state["apps"].items() if i in here):
        try:
            src, dst = box.data(f"repos/{STORE}/apps/{app_id}"), box.data(f"apps/{STORE}/{app_id}")
            version, data = m["store_version"], None
            if m.get("private"):           # the owner's own: from the copy kept in the Wizard home, nothing else
                own = stock_private.kept(home, app_id)
                version = _tipi(own)
                if version is None:
                    raise RuntimeError(f"its recipe is no longer kept in {own}; WIZARD_STOCK_RUNTIPI=0 on the "
                                       "installer takes this box back to how it ran")
                data = _tar(own)
                fill = 'mkdir -p "$2.wam-new" && tar -xf - -C "$2.wam-new"'
            else:
                fill = '[ -f "$1/config.json" ] && cp -a "$1" "$2.wam-new"'
            # Swapped by renames: a run killed at any point leaves a whole folder for the next one.
            box.sh('[ -e "$2" ] || [ ! -e "$2.wam-old" ] || mv "$2.wam-old" "$2"; '
                   f'rm -rf "$2.wam-new" "$2.wam-old"; {fill} && '
                   '{ [ ! -e "$2" ] || mv "$2" "$2.wam-old"; } && mv "$2.wam-new" "$2" && rm -rf "$2.wam-old"',
                   src, dst, **({"stdin": data} if data else {}))
            box.psql(f"UPDATE app SET version={int(version)} WHERE app_name={_q(app_id)} "
                     f"AND app_store_slug={_q(STORE)};")
            moved.append(app_id)
            if m.get("status") == "running":
                running.append(app_id)
        except Exception as e:  # noqa: BLE001 - reported per app; the rest still moves
            failed[app_id] = str(e)[:200] or type(e).__name__
    if prepare:
        prepare()
    restarted = restart(running) if restart and running else {}
    # A restart that failed leaves the app on its old containers: report it and keep the step retryable.
    failed.update({i: r for i, r in restarted.items() if str(r).startswith("error")})
    state.update(phase="done" if not failed else "finishing", moved=moved, failed=failed, restarted=restarted)
    write_state(home, state)
    return {"moved": moved, "failed": failed, "restarted": restarted}


# ------------------------------------------------------------------ back to the fork

TO_STOCK = "to-stock"


def _hands_off(home: Path, what: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / BUSY).write_text(f"{what} {os.getpid()}\n")


def busy(home: Path | None) -> bool:
    """True while a move has app folders to swap. Stock Runtipi runs then on the fork's raw recipes, and the stock-side
    watchers (grants, one-shot job labels, networks) would restart an app on one, which stock Runtipi can't start: the
    app ended up stopped (seen with Messenger, wizard-os#822), or its approved connections went (#1922)."""
    if home is None:
        from . import stock_runtipi
        home = stock_runtipi._home(None)
    try:
        return time.time() - (Path(home) / BUSY).stat().st_mtime < BUSY_MAX
    except OSError:
        return False


def moving_back(home: Path) -> bool:
    """`busy`, and back to the App Manager."""
    try:
        return busy(home) and not (Path(home) / BUSY).read_text().startswith(TO_STOCK)
    except OSError:                                  # over since
        return False


@contextlib.contextmanager
def _moving_back(home: Path):
    """Mark the way back as busy and hold the network lock (`wam network reconcile` waits), until the folders are
    swapped."""
    home.mkdir(parents=True, exist_ok=True)
    marker = home / BUSY
    with open(home / "networks.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            _hands_off(home, "to-fork")
            yield
        finally:
            marker.unlink(missing_ok=True)
            fcntl.flock(lock, fcntl.LOCK_UN)


def to_fork(root: Path, home: Path, box) -> dict:
    root, home = Path(root), Path(home)
    with _moving_back(home):
        return _to_fork(root, home, box)


def _to_fork(root: Path, home: Path, box) -> dict:
    """Before the App Manager starts again: turn the stock switch off, give every app that was not updated on stock
    its saved fork folder and version back, drop wam's share blocks (the App Manager mounts shares itself) and put
    the fork's store folder back. A box installed stock from the start has nothing saved: its apps keep the stock
    folders, which the App Manager runs as they are."""
    from . import stock_runtipi
    from .stock_grants import write_share_overlay, Files
    root, home = Path(root), Path(home)
    state = read_state(home)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    marker = home / stock_runtipi.FILE
    if state.get("direction") == "to-fork" and state.get("phase") == "swapped":
        if marker.exists():                          # done by an earlier run whose App Manager start didn't finish
            os.replace(marker, marker.with_name(f"{marker.name}.off-{stamp}"))
        return state
    restored, kept = [], {}
    moved_here = state.get("direction") == "to-stock" and state.get("saved")
    now = {a["id"]: a for a in installed(box) if a["store"] == STORE}
    # Running now (or on its way up): `settle` makes sure each of these runs again on the App Manager.
    running = sorted(i for i, a in now.items() if a["status"] in ("running", "starting", "restarting"))
    if moved_here:
        for app_id, m in sorted((state.get("apps") or {}).items()):
            a = now.get(app_id)
            if not a:
                kept[app_id] = "no longer installed"
                continue
            if a["version"] != int(m["store_version"]):
                kept[app_id] = "updated on stock Runtipi; keeps its newer folder"
                continue
            try:
                box.sh('[ -d "$1" ] || exit 3; rm -rf "$2.wam-new"; cp -a "$1" "$2.wam-new" && rm -rf "$2" && '
                       'mv "$2.wam-new" "$2"', box.data(f"{state['saved']}/apps/{app_id}"),
                       box.data(f"apps/{STORE}/{app_id}"))
                box.psql(f"UPDATE app SET version={int(m['version'])} WHERE app_name={_q(app_id)} "
                         f"AND app_store_slug={_q(STORE)};")
                restored.append(app_id)
            except Exception as e:  # noqa: BLE001
                kept[app_id] = f"could not restore: {str(e)[:160]}"
    # Share mounts: the App Manager writes them into the app's compose itself.
    files = Files(root)
    cfg = root / "user-config" / STORE
    unshared = []
    for d in sorted(cfg.iterdir()) if cfg.is_dir() else []:
        p = d / "docker-compose.yml"
        try:
            if p.is_file() and write_share_overlay(files, p, {}):
                unshared.append(d.name)
        except (OSError, ValueError, RuntimeError):
            pass
    fork_repo = state.get("fork_repo") if moved_here else None
    if (root / "repos" / STORE).exists():
        box.sh('mv "$1" "$2"', box.data(f"repos/{STORE}"), box.data(f"repos/.{STORE}-stock-{stamp}"))
    if fork_repo:
        box.sh('[ -d "$1" ] || exit 0; [ ! -e "$2" ] || exit 0; cp -a "$1" "$2"', box.data(fork_repo),
               box.data(f"repos/{STORE}"))
    out = {"direction": "to-fork", "phase": "swapped", "at": stamp, "restored": restored, "kept": kept,
           "unshared": unshared, "restart": sorted(set(restored) | set(unshared)), "running": running,
           "previous": state or None}
    write_state(home, out)
    # The switch goes off last: a run that stops before this still reads as a stock box, so the next
    # WIZARD_STOCK_RUNTIPI=0 run does the way back again (every step above is safe to repeat).
    if marker.exists():
        os.replace(marker, marker.with_name(f"{marker.name}.off-{stamp}"))
    stock_private.forget_all(home)
    return out


def settle(home: Path, restart=None, start=None) -> dict:
    """The App Manager runs again: restart the apps whose folder or shares changed, so it starts them its way, and
    start each app that ran before the way back and doesn't now (`start` skips the ones already running)."""
    state = read_state(home)
    if state.get("direction") != "to-fork" or state.get("phase") != "swapped":
        return {"restarted": {}, "note": "nothing to settle"}
    res = restart(state.get("restart") or []) if restart else {}
    again = [i for i in state.get("running") or [] if not str(res.get(i, "")).startswith(("recreated", "error"))]
    started = start(again) if start and again else {}
    res.update({i: r for i, r in started.items() if r != "running"})
    failed = {i: r for i, r in res.items() if str(r).startswith("error")}
    # Only the apps that failed are tried again on the next run.
    state.update(phase="swapped" if failed else "done", restarted=res, failed=failed, restart=sorted(failed))
    write_state(home, state)
    return {"restarted": res, "failed": failed}
