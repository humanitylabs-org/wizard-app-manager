"""What a switch from alongside to standard leaves on the host: the old host Hermes' home (#1920).

After docs/alongside-to-standard.md the main agent runs in a container and can't reach the host, so nobody cleaned up
there. Every WizardOS update and the nightly maintenance run `step`, which goes one stage at a time:

1. wait    until the container agent was seen healthy for HEALTHY_DAYS, checked at every run;
2. aside   the folder is renamed beside itself (`.hermes.wizardos-old-<stamp>`) with the launchers that start it.
           Nothing is deleted. The owner is told where it is, and when it will be deleted;
3. delete  KEEP_DAYS after the owner was told.

Only a home that `wam backup move-agent` copied into the container agent, and whose move was activated (the owner said
the old Hermes is off), is ever touched. Otherwise it stays, and `wam doctor` says why:
- stages 2 and 3 both need that nothing still uses the folder (`users`);
- it is not set aside when something was added to it after the activation: the owner still works with it;
- it is never deleted by itself when it holds something from after the copy, which the container agent does not have.
  The owner is told what, and `wam host-leftovers --delete` is his yes.
When the move was undone, or the box runs alongside again, a folder that was set aside goes back to its place.

`wam host-leftovers --keep` keeps it for good, `--put-back` also returns it. State: ~/.wizard-os/host-leftovers.json.
The hand-made host files of the same era are in wam/host_files.py.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .human_handoff import SKILL as HANDOFF_SKILL

STATE = "host-leftovers.json"
DAY = 86400
HEALTHY_DAYS = 3
KEEP_DAYS = 14
GRACE = 3600            # the end of the switch itself may still write to the old home
AGENT = "hermes-agent"
STORE_DATA_UNIT = "wizard-store-data.service"     # may run on the old Hermes' Node.js; it gets another one
ROW = "Leftovers of the old host Hermes"
RUN = {"capture_output": True, "text": True, "check": False}


class Stays(RuntimeError):
    """Why the old home is left where it is for now."""


# ---------------------------------------------------------------- what is remembered

def load(home) -> dict:
    try:
        st = json.loads((Path(home) / STATE).read_text())
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) else {}


def save(home, st: dict) -> None:
    p = Path(home) / STATE
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, indent=2) + "\n")
    os.replace(tmp, p)


@contextlib.contextmanager
def _only_one(home):
    """Yields False when another run (an update beside the nightly maintenance) is at it."""
    with open(Path(home) / (STATE + ".lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


# ---------------------------------------------------------------- the switch

def _journal(home, stamp) -> dict:
    try:
        j = json.loads((Path(home) / "restores" / str(stamp) / "journal.json").read_text())
    except (OSError, ValueError):
        return {}
    return j if isinstance(j, dict) else {}


def the_move(home) -> dict | None:
    """{stamp, hermes_home, copied_at, activated_at} of the newest activated `move-agent` on this box. An import is not
    enough: its backup may come from another machine, whose Hermes is not the one found here."""
    from .backup.move_agent import KIND
    found = None
    for p in sorted((Path(home) / "restores").glob("*/journal.json")):
        j = _journal(home, p.parent.name)
        src = ((j.get("manifest") or {}).get("source") or {}).get("hermes_home")
        if j.get("kind") == KIND and j.get("status") == "restored" and j.get("activated_at") and src:
            if not found or j["activated_at"] > found["activated_at"]:
                # `seconds` counts from before the copy to after `started_at`: this is never later than the copy
                copied = j["started_at"] - (j.get("receipt") or {}).get("seconds", DAY)
                found = {"stamp": p.parent.name, "hermes_home": str(src), "copied_at": copied,
                         "activated_at": int(j["activated_at"])}
    return found


def switched(home) -> bool:
    """This box ran alongside a host Hermes and is a standard box now."""
    from . import alongside, alongside_off
    return not alongside.load(Path(home)) and bool(alongside_off.host_hermes(home) or the_move(home))


# ---------------------------------------------------------------- is it still used?

def _names(path: Path, *more: Path) -> re.Pattern:
    """Finds `path` (or one of `more`), or anything in it, in a unit, a script or a settings file."""
    forms = {str(path.resolve())}
    for p in (path, *more):
        forms.add(str(p))
        with contextlib.suppress(ValueError):
            forms |= {f"{h}/{p.relative_to(Path.home())}" for h in ("~", "$HOME", "${HOME}", "%h")}
    return re.compile("(?:" + "|".join(map(re.escape, sorted(forms))) + r")(?![\w.-])")


def _text(p: Path) -> str:
    try:
        return p.read_text(errors="replace")
    except OSError:
        return ""


CONTAINER = re.compile(r"\bdocker[-/][0-9a-f]{64}\b")


def _processes(names: re.Pattern) -> list[str]:
    out = []
    for d in Path("/proc").glob("[0-9]*"):
        group = _text(d / "cgroup")
        if int(d.name) == os.getpid() or STORE_DATA_UNIT in group:
            continue
        seen = [_text(d / "cmdline").replace("\0", " ")]
        if CONTAINER.search(group):     # `~/.hermes` there is not this one: an app's own code may say it in a text
            seen = [m.group() for m in names.finditer(seen[0]) if m.group().startswith("/")]
        links = [d / "exe", d / "cwd"]
        with contextlib.suppress(OSError):
            links += (d / "fd").iterdir()
        for link in links:
            with contextlib.suppress(OSError):
                seen.append(os.readlink(link))
        if any(names.search(s) for s in seen):
            out.append(f"a running program ({_text(d / 'comm').strip() or '?'}, pid {d.name})")
    return out


def unit_files(d: Path) -> list[Path]:
    """Unit files written into `d` itself (not links to a package's units, not *.wants folders)."""
    with contextlib.suppress(OSError):
        return sorted(p for p in d.iterdir() if p.suffix in (".service", ".timer", ".path", ".socket")
                      and p.is_file() and not p.is_symlink())
    return []


def user_units() -> Path:
    return Path.home() / ".config/systemd/user"


SYSTEM_UNITS = Path("/etc/systemd/system")


def systemctl(*args: str, user: bool = True) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", *(["--user"] if user else []), *args], timeout=1500, **RUN)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def _services(names: re.Pattern) -> list[str]:
    out = []
    for d, user in ((user_units(), True), (SYSTEM_UNITS, False)):
        for p in unit_files(d):
            texts = [_text(p), *(_text(x) for x in sorted(d.glob(f"{p.name}.d/*.conf")))]
            if p.name == STORE_DATA_UNIT or not any(names.search(t) for t in texts):
                continue
            off = systemctl("is-enabled", p.name, user=user).stdout.strip() in ("disabled", "masked")
            if not off or systemctl("is-active", p.name, user=user).returncode == 0:
                out.append(f"the service {p.name}")
    return out


def _cron(names: re.Pattern) -> list[str]:
    try:
        text = subprocess.run(["crontab", "-l"], timeout=30, **RUN).stdout
    except (OSError, subprocess.SubprocessError):
        text = ""
    texts = [text, *(_text(p) for p in sorted(Path("/etc/cron.d").glob("*")))]
    return ["a cron job"] if any(names.search(line) for t in texts for line in t.splitlines()
                                 if not line.lstrip().startswith("#")) else []


def _apps(c, names: re.Pattern) -> list[str]:
    """Containers that mount it, and app settings that name it (a stopped app has no container)."""
    from .hand_overrides import _read
    from .network import docker_cmd
    out = []
    try:
        docker = docker_cmd()
        ids = subprocess.run([*docker, "ps", "-aq"], timeout=60, **{**RUN, "check": True}).stdout.split()
        fmt = "{{.Name}}{{range .Mounts}}\t{{.Source}}{{end}}"
        rows = subprocess.run([*docker, "inspect", "-f", fmt, *ids], timeout=60, **{**RUN, "check": True}).stdout \
            if ids else ""
        for name, *mounts in (row.split("\t") for row in rows.splitlines() if row):
            if any(names.search(m) for m in mounts):
                out.append(f"the container {name.lstrip('/')}")
        for p in sorted((c.runtipi_root / "user-config").glob("*/*/*")):
            if p.name in ("docker-compose.yml", "app.env") and names.search(_read(p)):
                out.append(f"the settings of {p.parent.name}")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        raise Stays(f"the apps could not be checked for it ({str(e)[:120]})") from None
    return out


def _mounts(path: Path) -> list[str]:
    points = [line.split()[4].encode().decode("unicode_escape")
              for line in _text(Path("/proc/self/mountinfo")).splitlines()]
    return [f"something is mounted in it ({m})" for m in points if Path(m) == path or path in Path(m).parents]


def launchers(path: Path) -> tuple[list[Path], list[str]]:
    """(the commands the Hermes installer made: they only start the old one; other commands that use it)."""
    names, mine, other = _names(path), [], []
    with contextlib.suppress(OSError):
        for p in sorted((Path.home() / ".local/bin").iterdir()):
            if p.is_symlink():
                uses = names.search(os.path.normpath(p.parent / os.readlink(p)))
            else:
                uses = p.is_file() and p.stat().st_size < 1 << 16 and names.search(_text(p))
            if uses and (p.name.startswith("hermes") or (p.is_symlink() and p.name in ("node", "npm", "npx"))):
                mine.append(p)
            elif uses:
                other.append(f"the command {p.name}")
    return mine, other


def _links(c, names: re.Pattern) -> list[str]:
    out = []
    for d in (Path.home(), c.runtipi_root / "media"):
        with contextlib.suppress(OSError):
            out += [f"the link {p}" for p in sorted(d.iterdir())
                    if p.is_symlink() and names.search(os.path.normpath(d / os.readlink(p)))]
    return out


def users(c, path: Path) -> list[str]:
    """Everything on this box that still uses the folder."""
    mine, other = launchers(path)
    real, names, calls = path.resolve(), _names(path), _names(path, *mine)     # a service may call the command
    inside = [p for p in (Path.home(), Path(c.home), c.runtipi_root, Path(__file__))
              if real == p.resolve() or real in p.resolve().parents]
    return [f"{p} is in it" for p in inside] + _mounts(real) + _processes(names) + _services(calls) + _cron(calls) \
        + _apps(c, names) + other + _links(c, names)


# ---------------------------------------------------------------- was anything added to it?

# What a move leaves out besides `keep_in_place` (stock `hermes backup` skips it: installed code, rebuilt caches), and
# what a gateway writes by only starting, ticking and stopping. At the top of the home or of a profile:
NOT_OWN = {"installs", "tools", "state", "gateway", "telemetry", "portal-recovery", "lost+found", "browser_profiles",
           "plugin-update-checks", ".clean_shutdown", ".disk_reserve", "channel_directory.json", "gateway-starts.log",
           "response_store.db", "runs_idempotency.db", "spawn-ledger.json", "cron/ticker_heartbeat",
           "cron/ticker_last_success", ".gateway-planned-stop.json", ".gateway-takeover.json", ".restart_pending.json",
           ".restart_notify.json", ".restart_last_processed.json", ".restart_failure_counts",
           "skills/.bundled_manifest", "skills/.bundled_references.json",
           f"skills/{HANDOFF_SKILL}/SKILL.md"}      # the last: WizardOS put it there
REBUILT = {"__pycache__", ".git", "node_modules", "site-packages", "checkpoints", "browser-profile", "browser-profiles",
           ".venv", "venv", ".cache", ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache"}   # anywhere
# Step 4 of the switch (`wizard unlink`) writes the old home's settings back, after the copy.
UNLINK_WRITES = {"config.yaml", ".env", "plugins/.install-metadata.json"}
# Opening a database writes to its file, so these count by their newest entry.
NEWEST = {"state.db": ("chats", "select max(timestamp) from messages"),
          "kanban.db": ("tasks", "select max(created_at) from task_events")}


def _newest(db: Path) -> float:
    with contextlib.closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as con:
        return float(con.execute(NEWEST[db.name][1]).fetchone()[0] or 0)


def _not_own(rel: Path) -> bool:
    from .backup.agents import keep_in_place
    from .backup.move_agent import RUNTIME_NAMES
    from .phone_sync import OWNER_FEED
    if rel == OWNER_FEED:
        return True
    if rel.parts[0] == "profiles" and len(rel.parts) > 2:
        rel = Path(*rel.parts[2:])
    return rel.parts[0] in NOT_OWN or str(rel) in NOT_OWN or rel.name in REBUILT | RUNTIME_NAMES \
        or keep_in_place(str(rel))


def added_since(path: Path, since: float, skip: set[str] | frozenset = frozenset()) -> str | None:
    """The first thing of the owner's in this Hermes home that is newer than `since`. `skip`: files not to look at."""
    def unreadable(e: OSError):
        raise Stays(f"{e.filename} can't be read")
    for d, dirs, files in os.walk(path, onerror=unreadable):
        rel = Path(d).relative_to(path)
        dirs[:] = [n for n in dirs if not _not_own(rel / n)]
        for r in (rel / n for n in files if not _not_own(rel / n) and str(rel / n) not in skip):
            try:
                if r.name in NEWEST and (len(r.parts) == 1 or (r.parts[0] == "profiles" and len(r.parts) == 3)):
                    if _newest(path / r) > since:
                        return f"{NEWEST[r.name][0]} ({r})"
                elif (path / r).lstat().st_mtime > since:
                    return str(r)
            except FileNotFoundError:
                continue
            except sqlite3.Error as e:
                raise Stays(f"{path / r} can't be read ({e})") from None
    return None


def _unused(c, path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise Stays(f"{path} is not a plain folder")
    used = users(c, path)
    if used:
        raise Stays("still used by " + ", ".join(used[:4]) + (f" and {len(used) - 4} more" if len(used) > 4 else ""))


# ---------------------------------------------------------------- the stages

def _agent_trouble(rt) -> str | None:
    """Why the container agent is not healthy right now."""
    from .cli import STORE
    from .hand_retire import _container_trouble
    urn = f"{AGENT}:{STORE}"
    try:
        status = rt.wait_status(urn, {"running"}, 180)
    except Exception as e:  # noqa: BLE001 - Runtipi not answering
        return f"its state can't be read ({str(e)[:120]})"
    return _container_trouble(urn) if status == "running" else f"it is {status or 'not installed'}"


def _size(path: Path) -> int:
    try:
        out = subprocess.run(["du", "-sxB1", str(path)], timeout=1800, **RUN).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    return int(out.split()[0]) if out.split() else 0


def _date(t: float) -> str:
    return time.strftime("%-d %B %Y", time.localtime(t))


def _store_data(c) -> None:
    """The Store data service may run on the old Hermes' Node.js: write it again, with one that is still there."""
    from .cli import store_data_cmd
    if not (user_units() / STORE_DATA_UNIT).is_file():
        return
    try:
        res = store_data_cmd(c)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        res = {"state": "error", "error": str(e)}
    if res.get("state") == "error":
        raise Stays(f"the App Store's data service needs its Node.js ({str(res.get('error'))[:200]})")


def _put_back(c, st: dict) -> None:
    """The folder and its launchers go back to where they were."""
    h = st["hermes"]
    path, aside = Path(h["path"]), Path(h["aside"])
    if aside.is_dir():
        if os.path.lexists(path):
            raise Stays(f"{path} exists again, so {aside} can't go back there")
        os.rename(aside, path)
    for name in h.get("launchers") or []:
        kept = path / ".wizardos-launchers" / Path(name).name
        if os.path.lexists(kept) and not os.path.lexists(name):
            os.rename(kept, name)
    with contextlib.suppress(OSError):
        (path / ".wizardos-launchers").rmdir()
    st["hermes"] = {"move": h["move"], "path": str(path), "stage": "wait", "healthy_since": None,
                    "keep": bool(h.get("keep"))}
    save(c.home, st)


def _set_aside(c, st: dict, now: float) -> None:
    h = st["hermes"]
    path = Path(h["path"])
    aside = path.with_name(f"{path.name}.wizardos-old-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}")
    mine, _ = launchers(path)
    h.update(stage="moving", aside=str(aside), launchers=[str(p) for p in mine])
    save(c.home, st)
    try:
        os.rename(path, aside)
        (aside / ".wizardos-launchers").mkdir(exist_ok=True)
        for p in mine:
            os.rename(p, aside / ".wizardos-launchers" / p.name)
        _store_data(c)
    except (OSError, Stays) as e:
        _put_back(c, st)
        with contextlib.suppress(Stays):
            _store_data(c)
        raise Stays(str(e)) from None
    h.update(stage="aside", aside_at=int(now), bytes=_size(aside))
    save(c.home, st)


def _tell(c, st: dict, now: float) -> None:
    """The days until it is deleted count from when the owner was told."""
    from .app_updates import _notify
    from .cli import registry_apps
    h = st["hermes"]
    gone = now + KEEP_DAYS * DAY
    only = h.get("only_here")
    then = (f"It also holds something from after that copy, which your Wizard's agent does not have: {only}. So it is "
            "not deleted by itself. When you don't need it, run `wam host-leftovers --delete` in a terminal on this "
            "computer." if only else
            f"It will be deleted on {_date(gone)} to free the space. To keep it, run `wam host-leftovers --keep` in a "
            "terminal on this computer before then.")
    told = _notify(c, "Your old Hermes was set aside",
                   f"Your Wizard has its own agent now, so the old Hermes on this computer was moved to {h['aside']} "
                   f"({h['bytes'] / 1e9:.1f} GB). Its chats, memory and schedules were copied to your Wizard's agent "
                   f"when you switched. {then}", required=True)
    if told or "notifications" not in registry_apps(c):
        h["delete_after"] = int(gone)
        save(c.home, st)


def _delete(c, st: dict, now: float) -> None:
    h = st["hermes"]
    aside = Path(h["aside"])
    h["stage"] = "deleting"
    save(c.home, st)
    shutil.rmtree(aside, ignore_errors=True)
    if aside.is_dir():      # files an agent's container wrote as another user
        from .backup.box import Box
        from .network import docker_cmd
        try:
            subprocess.run([*docker_cmd(), "run", "--rm", "--network", "none", "-u", "0:0", "-v", f"{aside}:/gone",
                            "--entrypoint", "find", Box(c.home, c.runtipi_root).appdata.image(), "/gone", "-xdev",
                            "-mindepth", "1", "-delete"], timeout=3600, **RUN)
            aside.rmdir()
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            raise Stays(f"part of it could not be deleted ({str(e)[:160]}); tried again at the next run") from None
    st["hermes"] = {"move": h["move"], "path": h["path"], "stage": "deleted", "deleted_at": int(now),
                    "bytes": h.get("bytes")}
    save(c.home, st)


def _advance(c, rt, st: dict, now: float) -> None:
    """One stage further when it is time. Raises Stays with the reason when it isn't."""
    from . import alongside, alongside_off
    h = st.get("hermes") or {}
    off = bool(alongside.load(Path(c.home)))
    if h.get("stage") in ("moving", "aside") and (off or _journal(c.home, h["move"]).get("status") == "undone"):
        _put_back(c, st)
        return
    if off:
        return
    if h.get("stage") == "moving":      # a run cut off half way
        _put_back(c, st)
        h = st["hermes"]
    move = the_move(c.home)
    if h.get("stage") not in ("aside", "deleting"):
        if not move:
            path = alongside_off.host_hermes(c.home)
            st.pop("hermes", None)
            if path and os.path.lexists(path):
                st["hermes"] = {"move": None, "path": path, "stage": "wait", "keep": bool(h.get("keep"))}
                raise Stays("it was not copied into your Wizard's agent with `wam backup move-agent`")
            return
        if h.get("stage") == "deleted" and h["move"] == move["stamp"]:
            return
        if h.get("move") != move["stamp"]:
            h = st["hermes"] = {"move": move["stamp"], "path": move["hermes_home"], "stage": "wait",
                                "healthy_since": None, "keep": bool(h.get("keep"))}
        if not os.path.lexists(h["path"]):
            st.pop("hermes")
            save(c.home, st)
            return
    if h["stage"] == "aside" and not os.path.lexists(h["aside"]):      # the owner deleted it
        st["hermes"] = {"move": h["move"], "path": h["path"], "stage": "deleted", "deleted_at": int(now)}
        save(c.home, st)
        return
    if h.get("keep"):
        return
    if h["stage"] == "deleting":
        _delete(c, st, now)
        return
    if not move or move["stamp"] != h["move"]:
        raise Stays("the record of the switch is gone, so it can't be checked")
    trouble = _agent_trouble(rt)
    h["healthy_since"] = None if trouble else h.get("healthy_since") or int(now)
    save(c.home, st)
    if trouble:
        raise Stays(f"your Wizard's agent is not healthy: {trouble}")
    if now < h["healthy_since"] + HEALTHY_DAYS * DAY:
        raise Stays(f"it is set aside once your Wizard's agent has run well until "
                    f"{_date(h['healthy_since'] + HEALTHY_DAYS * DAY)}")
    if h["stage"] == "wait":
        _unused(c, Path(h["path"]))
        new = added_since(Path(h["path"]), move["activated_at"] + GRACE)
        if new:
            raise Stays(f"something was added to it after the switch: {new}")
        h["only_here"] = added_since(Path(h["path"]), move["copied_at"], UNLINK_WRITES)
        _set_aside(c, st, now)
    elif h.get("only_here") and not h.get("delete_ok"):
        h["only_here"] = added_since(Path(h["aside"]), move["copied_at"], UNLINK_WRITES)
        if not h["only_here"]:      # he was told it stays: the days start when he hears that it goes after all
            h["delete_after"] = None
    if not h.get("delete_after"):
        _tell(c, st, now)
    if not h.get("delete_after") or now < h["delete_after"]:
        return
    if (Path(h["path"]) / "config.yaml").exists():
        raise Stays(f"a Hermes is in {h['path']} again")
    _unused(c, Path(h["aside"]))
    if not h.get("delete_ok"):
        h["only_here"] = added_since(Path(h["aside"]), move["copied_at"], UNLINK_WRITES)
        if h["only_here"]:
            raise Stays(f"your Wizard's agent does not have everything in it: {h['only_here']}; "
                        "`wam host-leftovers --delete` deletes it anyway")
    _delete(c, st, now)


def schedules(c, host_runs: bool | None = None) -> str | None:
    """The old Hermes' schedules stay paused as long as the container agent runs them (wizard-os#2081)."""
    from .backup import host_schedules
    from .backup.box import Box
    try:
        host_schedules.settle(Box(c.home, c.runtipi_root), host_runs)
    except (OSError, ValueError) as e:
        print(f"WARNING: the schedules of the old host Hermes could not be changed: {e}", file=sys.stderr)
        return str(e)


def step(c, rt, now: float | None = None) -> dict | None:
    """Every update and every night. Never raises. None: this box never made the switch."""
    from . import host_files, restore_lock
    if not getattr(c, "home", None):
        return None
    st = load(c.home)
    if not st and not switched(c.home):
        return None
    try:
        with _only_one(c.home) as mine, restore_lock.no_restore(c.runtipi_root, wait=False) as free:
            if not mine or not free:
                return describe(c.home)
            st = load(c.home)
            schedules(c)
            try:
                _advance(c, rt, st, now or time.time())
                why = None
            except Stays as e:
                why = str(e)
            if st.get("hermes"):
                st["hermes"]["why"] = why
            save(c.home, st)
            if switched(c.home):
                host_files.tidy(c, st)
            save(c.home, st)
    except Exception as e:  # noqa: BLE001 - never stops an update
        print(f"WARNING: leftovers of the old host Hermes not checked: {type(e).__name__}: {e}", file=sys.stderr)
    return describe(c.home)


def back_for_alongside(c) -> None:
    """`wam alongside` needs the host Hermes where it was."""
    with _only_one(c.home) as mine:
        st = load(c.home)
        if not mine:
            raise SystemExit("an update is looking at the host Hermes right now: try again in a few minutes")
        if (st.get("hermes") or {}).get("stage") in ("moving", "aside"):
            try:
                _put_back(c, st)
            except (OSError, Stays) as e:
                raise SystemExit(f"the host Hermes was set aside at {st['hermes'].get('aside')} and could not be put "
                                 f"back: {e}") from None
        why = schedules(c, host_runs=True)
        if why:
            raise SystemExit(f"nothing was changed: the host Hermes' schedules could not be given back: {why}")


def delete_now(c, rt, now: float | None = None) -> dict | None:
    """The owner's yes (`--delete`): an old home that was set aside goes at once. What uses it still stops this."""
    with _only_one(c.home) as mine:
        st = load(c.home)
        h = st.get("hermes") or {}
        if not mine or h.get("stage") != "aside":
            raise SystemExit("no old host Hermes is set aside here" if mine else
                             "an update is looking at it right now: try again in a few minutes")
        h.update(delete_ok=True, delete_after=1, keep=False)
        save(c.home, st)
    return step(c, rt, now)


def choose(c, put_back: bool) -> dict:
    """The owner keeps the old home (`--keep`), or also wants it back in its place (`--put-back`)."""
    with _only_one(c.home) as mine:
        if not mine:
            raise SystemExit("an update is looking at it right now: try again in a few minutes")
        st = load(c.home)
        if (st.get("hermes") or {}).get("stage") not in ("wait", "aside", None):
            raise SystemExit(f"too late: it is {st['hermes']['stage']}")
        move = the_move(c.home)
        if not st.get("hermes"):
            if not move:
                raise SystemExit("there is no old host Hermes here")
            st["hermes"] = {"move": move["stamp"], "path": move["hermes_home"], "stage": "wait", "healthy_since": None}
        if put_back and st["hermes"]["stage"] == "aside":
            try:
                _put_back(c, st)
            except Stays as e:
                raise SystemExit(str(e)) from None
        st["hermes"].update(keep=True, why=None)
        save(c.home, st)
    return describe(c.home)


# ---------------------------------------------------------------- what the owner and `wam doctor` see

def _hermes_line(h: dict) -> str | None:
    why = f" ({h['why']})" if h.get("why") else ""
    if h.get("stage") in ("aside", "deleting"):
        when = "kept, as you chose" if h.get("keep") else \
            f"kept because only it has {h['only_here']} (`wam host-leftovers --delete`)" if h.get("only_here") else \
            f"deleted after {_date(h['delete_after'])}" if h.get("delete_after") else "kept until you are told about it"
        return f"old Hermes set aside at {h['aside']}, {when}{'' if h.get('only_here') else why}"
    if h.get("stage") in ("wait", "moving"):
        return f"old Hermes still at {h['path']}" + (", kept as you chose" if h.get("keep") else why)
    return None


def describe(home) -> dict:
    from . import host_files
    st = load(home)
    lines = [x for x in [_hermes_line(st.get("hermes") or {}), *host_files.lines(st)] if x]
    return {**st, "left": lines}


def doctor_row(home) -> tuple[str, bool | None, str] | None:
    if not load(home) and not switched(home):
        return None
    left = describe(home)["left"]
    return (ROW, None if left else True, "; ".join(left) or "none: this box is as a standard one")
