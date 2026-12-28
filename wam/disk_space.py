"""Free regenerable disk space, and warn the owner before the disk fills (wizard-app-manager#1887).

`wam serve` checks how full the disk is every few minutes, while the switch `wizard/disk-space` is on (off: nothing is
read, written or removed). One disk reading is cheap; everything below happens only when it is needed:

- From 75% full, `clean()` removes the caches on a fixed list and nothing else: tool downloads (uv, npm, pip, yarn, Go)
  of the owner's account and of the agents, browser metrics older than a day, work folders a crashed backup left, the
  Docker build cache, and old versions of app images that the registry confirms it still has. A cache a program runs
  from, or that changed in the last minute, is left and named. It never looks for "large" or "old" files to remove.
- Crossing into a new band (75%, 90%) sends one notification: how full, what was cleared, the biggest folders, what
  could not be cleared. The band counts again only after usage fell 5 points below it.
- What it knows (the band told, a finished notice Notifications has not taken yet, the last clearing and folder sizes)
  is one record, kept in memory and saved when the disk takes it: a full disk is the normal case here. A notice is
  written once; trying again only delivers that text.
- The reading for agents goes to `disk-space.json`, in the Wizard home and in the Agent Service's own home, readable by
  nobody else (it names the owner's folders). The Service serves it as the read-only tool `wizard_disk`. It is output:
  nothing here reads it back.

`wam disk space` shows the same reading at any time; `--check` runs the check now.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

SWITCH = "wizard/disk-space"
BANDS = (90, 75)                     # percent full, highest first
REARM = 5                            # a band counts again once usage fell this far below it
WATCH_EVERY_S = 300.0
CLEAN_EVERY_S = {90: 3600, 75: 6 * 3600}
MEASURE_EVERY_S = 24 * 3600          # the folder sizes behind the agents' tool; sooner when the disk moved this much:
MEASURE_MOVED = 3
BUSY_WAIT_S = 1800                   # an update or backup is running: clean after it, but warn after this long anyway
SETTLE_WAITS, SETTLE_S = 2, 40       # caches written in the last minute get this long to settle
NOTICE_KEEP_S = 86400                # a notice Notifications didn't take is offered this long, then written anew
STALE_WORK_S = 24 * 3600
IMAGE_KEEP_S = 2 * 86400             # an image fetched more recently may belong to an update or a rollback
IMAGE_KEEP_BUILT_S = 7 * 86400       # Docker doesn't always say when it was fetched: then its build date
REGISTRY_BUDGET_S = 180
PUBLIC, STATE, LOCK = "disk-space.json", "disk-space-state.json", "disk-space.lock"
SCHEMA = "wizard.disk-space/1"
GB = 1024 ** 3

# Name and place below a home folder. Every one is a download or build cache its tool fills again by itself.
CACHES = (("uv cache", ".cache/uv"), ("npm cache", ".npm/_cacache"), ("pip cache", ".cache/pip"),
          ("yarn cache", ".cache/yarn"), ("Go build cache", ".cache/go-build"))
# Agents' home folders inside Runtipi's app-data: the main agent's, then the Agent Service's own agents'.
AGENT_HOMES = ("*/*/data/home", "*/*/data/wizard-os/agents/*/home", "*/*/data/wizard-os/agents/*/home/home",
               "wizard-os/agents/*/home", "wizard-os/agents/*/home/home")
WORK_DIRS = ("export-*", "restic-*", "move-agent-*")   # wam/backup's own temporary folders

# Remove <parent $1>/<name $2>. It enters the folder first and works on names inside it, so a link an agent put on the
# path can never lead the removal elsewhere; renaming first means a tool never meets a half-removed cache.
CLEAR_SH = r"""
cd -P -- "$1" 2>/dev/null || exit 3
[ "$(pwd -P)" = "$1" ] || exit 4
rm -rf "./$2.wizard-clearing"
[ -d "./$2" ] && [ ! -L "./$2" ] || exit 3
[ -z "$(find "./$2" -mmin -1 2>/dev/null | head -n 1)" ] || exit 5
k=$(du -xsk "./$2" 2>/dev/null | cut -f1)
mv "./$2" "./$2.wizard-clearing" && rm -rf "./$2.wizard-clearing" || exit 6
echo "${k:-0}"
"""
HOMES_SH = """
cd "$1" || exit 1
shift
for g in "$@"; do for d in $g; do [ ! -d "$d" ] || echo "$d"; done; done
"""
METRICS_SH = r"""
find "$1" -xdev -path "$2" -prune -o -type f -path '*/BrowserMetrics/BrowserMetrics-*.pma' -mtime +0 \
  -exec du -k {} + 2>/dev/null | awk '{s += $1} END {print s + 0}'
find "$1" -xdev -path "$2" -prune -o -type f -path '*/BrowserMetrics/BrowserMetrics-*.pma' -mtime +0 \
  -exec rm -f {} + 2>/dev/null
exit 0
"""


# --- small helpers ------------------------------------------------------------------------------------------------

def _load(p: Path) -> dict:
    try:
        doc = json.loads(p.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(p: Path, doc: dict) -> None:
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps(doc, indent=1) + "\n")
        tmp.replace(p)
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


_records: dict[Path, dict] = {}


def _recall(p: Path) -> dict:
    """The newest record: this process's own, or the file (another `wam` may have written it since)."""
    return json.loads(json.dumps(max(_records.get(p) or {}, _load(p), key=lambda r: r.get("at", 0))))


def _remember(p: Path, record: dict) -> None:
    _records[p] = record
    with suppress(OSError):          # full: it stays in memory and is saved at the next check
        _write(p, record)


def _stamp(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def gb(n: float) -> str:
    v = n / GB
    return f"{v:.0f} GB" if v >= 10 else f"{v:.1f} GB" if v >= 0.95 else f"{n / 1024 ** 2:.0f} MB"


def _inside(script: str, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
    """A script as root in the runtipi container, which mounts app-data and media whatever user owns the files."""
    from .app_rename import _sh
    return _sh(script, *args, timeout=timeout)


def _here(script: str, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", script, "_", *args], capture_output=True, timeout=timeout)


# --- reading ------------------------------------------------------------------------------------------------------

def reading(path: Path) -> dict:
    """How full the disk holding `path` is, counted as `df` does (space kept back for root is not free)."""
    v = os.statvfs(path)
    used, free = (v.f_blocks - v.f_bfree) * v.f_frsize, v.f_bavail * v.f_frsize
    return {"percent": -(-100 * used // max(1, used + free)), "total_bytes": v.f_blocks * v.f_frsize,
            "used_bytes": used, "free_bytes": free}


def fullest(c) -> tuple[dict, int]:
    """The fullest disk WizardOS keeps things on (reading, device): the Wizard home, Runtipi or Docker."""
    best = None
    for p in (Path(c.home), Path(c.runtipi_root), Path("/var/lib/docker")):
        try:
            got, dev = reading(p), os.stat(p).st_dev
        except OSError:
            continue
        if best is None or got["percent"] > best[0]["percent"]:
            best = got, dev
    if best is None:
        raise OSError("the disk could not be read")
    return best


def _du_lines(p: subprocess.CompletedProcess) -> list[tuple[str, int]]:
    out = []
    for line in (p.stdout or b"").decode(errors="replace").splitlines():
        size, _, path = line.partition("\t")
        if size.isdigit() and path:
            out.append((path, int(size) * 1024))
    return out


def _du(paths: list[Path]) -> list[tuple[str, int]]:
    """Sizes as this user sees them (what it can't read counts under "everything else")."""
    if not paths:
        return []
    return _du_lines(subprocess.run(["nice", "-n", "19", "du", "-xsk", "--", *map(str, paths)],
                                    capture_output=True, timeout=1800))


def _du_runtipi(depth: int, inside: str, outside: Path) -> list[tuple[str, int]]:
    """Paths relative to the folder, `depth` levels down, read as root in the runtipi container when it runs."""
    try:
        p = _inside('nice -n 19 du -xka -d "$1" "$2" 2>/dev/null; exit 0', str(depth), inside, timeout=1800)
        rows = [(path[len(inside):].strip("/"), n) for path, n in _du_lines(p)]
        if p.returncode == 0 and rows:
            return [r for r in rows if r[0].count("/") == depth - 1 and r[0]]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        found = _du(sorted(outside.glob("/".join("*" * depth))))
        return [(str(Path(path).relative_to(outside)), n) for path, n in found]
    except OSError:
        return []


def _size(text: str) -> int:
    m = re.match(r"([\d.]+)\s*([kKMGT]?)i?B", text or "")
    return int(float(m.group(1)) * 1000 ** " KMGT".index(m.group(2).upper() or " ")) if m else 0


def _docker_sizes(docker: list[str]) -> dict[str, int]:
    p = subprocess.run(docker + ["system", "df", "--format", "{{json .}}"], capture_output=True, text=True, timeout=300)
    rows = [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]
    return {r.get("Type", ""): _size(r.get("Size", "")) for r in rows}


def folders(c, disk: dict, dev: int) -> list[dict]:
    """The biggest folders on that disk, largest first, in the owner's words. `kind` files|app|home|system and `app`
    tell the Agent Service which rows an agent with fewer rights may see."""
    from .app_rename import app_data_dir
    root, home, user = Path(c.runtipi_root), Path(c.home), Path.home()
    names = {a.get("id"): a.get("name") for a in _load(home / "apps.json").get("apps") or [] if isinstance(a, dict)}
    rows: list[dict] = []

    def add(name: str, n: int, kind: str, **more) -> None:
        if n >= 1024 ** 2:
            rows.append({"name": name, "bytes": n, "kind": kind, **more})

    def here(p: Path) -> bool:
        try:
            return os.stat(p).st_dev == dev
        except OSError:
            return False

    if here(root / "app-data"):
        try:
            inside = app_data_dir()
        except Exception:  # noqa: BLE001 - no runtipi container right now: read what this user can
            inside = "/app-data"
        for rel, n in _du_runtipi(2, inside, root / "app-data"):
            app = rel.split("/")[1]
            kept = rel.startswith(".wam-kept-data/")
            if not kept and not rel.startswith("wizard-os/"):
                add(f"{names.get(app) or app} (app data)", n, "app", app=app)
            elif kept:
                add("Data kept from removed apps", n, "system")
    if here(root / "media"):
        for rel, n in _du_runtipi(1, "/data/media", root / "media"):
            add(f"Files › {rel}", n, "files")
    if here(root / "backups"):
        add("App update backups", sum(n for _, n in _du_runtipi(1, "/data/backups", root / "backups")), "system")
    if here(user):
        skip = {root.resolve(), home.resolve()}
        try:
            own = [p for p in user.iterdir() if not p.is_symlink() and p.resolve() not in skip]
        except OSError:
            own = []
        for path, n in _du(own):
            add(f"Home folder › {Path(path).name}", n, "home")
        add("WizardOS itself", sum(n for _, n in _du([home])), "system")
    if here(Path("/var/lib/docker")):
        from .agent_link import _docker
        try:
            sizes = _docker_sizes(_docker())
        except (OSError, ValueError, subprocess.SubprocessError):
            sizes = {}
        add("App programs (Docker images)", sizes.get("Images", 0) + sizes.get("Containers", 0), "system")
        add("App storage (Docker volumes)", sizes.get("Local Volumes", 0), "system")
        add("Docker build cache", sizes.get("Build Cache", 0), "system")
    add("System and everything else", disk["used_bytes"] - sum(r["bytes"] for r in rows), "system")
    merged: dict[str, dict] = {}
    for r in rows:
        if r["name"] in merged:
            merged[r["name"]]["bytes"] += r["bytes"]
        else:
            merged[r["name"]] = r
    return sorted(merged.values(), key=lambda r: -r["bytes"])


# --- clearing -----------------------------------------------------------------------------------------------------

class Report:
    """What a clean did: `cleared` [{name, bytes}] and `kept` [{name, reason}], one row per name."""

    def __init__(self) -> None:
        self.cleared: dict[str, int] = {}
        self.kept: dict[str, str] = {}

    def done(self, name: str, n: int) -> None:
        if n > 0:
            self.cleared[name] = self.cleared.get(name, 0) + n

    def public(self) -> dict:
        return {"cleared": [{"name": k, "bytes": v} for k, v in sorted(self.cleared.items(), key=lambda x: -x[1])],
                "kept": [{"name": k, "reason": v} for k, v in self.kept.items()]}


def _commands(proc: Path = Path("/proc")) -> str:
    """The paths and words every program on the box was started with, containers included, one per line; raises when
    they can't all be seen. A whole script given as one argument only mentions paths, so it is left out."""
    try:
        (proc / "1" / "cmdline").read_bytes()
    except OSError as e:
        raise RuntimeError(f"the running programs could not be read ({e})") from None
    out: set[str] = set()
    for p in proc.glob("[0-9]*/cmdline"):
        try:
            out.update(p.read_bytes().decode(errors="replace").split("\0"))
        except OSError:      # it ended meanwhile
            continue
    return "\n".join(sorted(a for a in out if a and not re.search(r"\s", a)))


# The steps below are generators, run by `_drive()`: at every `yield` the box's locks are let go, so a backup or update
# that wants to start never waits for a whole clearing. What a step yields is run without them and its result sent back.

def _clear_places(places: list[tuple], rep: Report, sleep):
    """Clear each (label, run, folder, in_use); one that is being written gets time to settle, then stays."""
    for wait in range(SETTLE_WAITS + 1):
        writing = []
        for label, run, folder, in_use in places:
            if in_use(_commands()):
                rep.kept[label] = "in use"
                continue
            p = run(CLEAR_SH, str(folder.parent), folder.name)
            if p.returncode == 0:
                rep.done(label, int(p.stdout.split()[-1]) * 1024)
            elif p.returncode == 5:
                writing.append((label, run, folder, in_use))
            elif p.returncode != 3:           # 3: not there
                rep.kept[label] = "could not be removed"
            yield
        if writing and wait < SETTLE_WAITS:
            yield lambda: sleep(SETTLE_S)
        places = writing
    rep.kept.update({label: "in use" for label, *_ in places})


def _clear_own_caches(rep: Report, sleep):
    user = Path.home()
    return _clear_places([(label, _here, user.resolve() / rel, lambda running, d=f"{user}/{rel}/": d in running)
                          for label, rel in CACHES], rep, sleep)


def _clear_agent_caches(rep: Report, sleep):
    """The same caches of every agent. Their files belong to other users: as root."""
    from .app_rename import app_data_dir
    base, user = app_data_dir(), f"{Path.home()}/"
    listed = _inside(HOMES_SH, base, *AGENT_HOMES)
    if listed.returncode:
        raise RuntimeError("the agents' folders could not be listed")
    yield from _clear_places([(f"agents' {label}", _inside, Path(base, d, rel),
                               lambda running, d=f"/{rel}/": d in running.replace(user, ""))
                              for d in listed.stdout.decode(errors="replace").splitlines()
                              for label, rel in CACHES], rep, sleep)


def _clear_metrics(root: Path, rep: Report):
    from .app_rename import app_data_dir
    for run, where, skip in ((_here, lambda: str(Path.home()), str(root)), (_inside, app_data_dir, "/none")):
        p = run(METRICS_SH, where(), skip)
        if p.returncode:
            raise RuntimeError("the browsers' folders could not be searched")
        rep.done("old browser metrics", int((p.stdout.split() or [b"0"])[0]) * 1024)
        yield


def _clear_backup_work(home: Path, rep: Report, now: float):
    """Temporary folders of a backup that was killed. The caller holds the backup lock, so none is in use."""
    work = Path(os.environ.get("WAM_BACKUP_WORK") or home / "backup-work")
    for d in [d for g in WORK_DIRS for d in work.glob(g)]:
        if d.is_dir() and not d.is_symlink() and now - d.stat().st_mtime > STALE_WORK_S:
            n = sum(size for _, size in _du([d]))
            shutil.rmtree(d, ignore_errors=True)
            if d.exists():
                rep.kept["old backup work folders"] = "could not be removed"
            else:
                rep.done("old backup work folders", n)
            yield


def _named_images(root: Path, home: Path) -> str:
    """Every recipe and record that can name an image; an image named in one is kept."""
    files = [root / "docker-compose.yml", *root.glob("user-config/*.yml"), *home.glob("*.json"),
             *(f for top in ("apps", "repos", "user-config") for f in root.glob(f"{top}/**/docker-compose.*"))]
    return "\n".join(f.read_text(errors="replace") for f in files if f.is_file())


def _epoch(stamp: str) -> float:
    import calendar
    try:
        return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def old_images(images: list[dict], used: set[str], named: str, now: float) -> list[dict]:
    """Images that are an older version of one a container uses: from the same registry repository, used by no
    container, named in no recipe, and not fetched lately. Anything else (an image the owner built or pulled) stays."""
    def repos(i: dict) -> set[str]:
        return {d.split("@", 1)[0] for d in i.get("RepoDigests") or []} \
            | {t.split("@", 1)[0] if "@" in t else t.rpartition(":")[0] for t in i.get("RepoTags") or []}

    ours = {r for i in images if i["Id"] in used for r in repos(i) if "." in r.split("/", 1)[0]}
    out = []
    for i in images:
        refs = [*(i.get("RepoTags") or []), *(i.get("RepoDigests") or [])]
        fetched = _epoch((i.get("Metadata") or {}).get("LastTagTime") or "")
        since, keep = (fetched, IMAGE_KEEP_S) if fetched > 0 else (_epoch(i.get("Created") or ""), IMAGE_KEEP_BUILT_S)
        if (i["Id"] not in used and i.get("RepoDigests") and repos(i) <= ours and now - since >= keep
                and not any(r.split("@", 1)[-1] in named for r in refs) and i["Id"] not in named):
            out.append(i)
    return out


def _clear_docker(root: Path, home: Path, rep: Report, now: float):
    from .agent_link import _docker
    docker = _docker()

    def run(*args: str, timeout: int = 300) -> subprocess.CompletedProcess:
        return subprocess.run(docker + list(args), capture_output=True, text=True, timeout=timeout)

    def old() -> list[dict]:
        ps = run("ps", "-aq", "--no-trunc").stdout.split()
        ids = sorted(set(run("image", "ls", "-q", "--no-trunc").stdout.split()))
        got = run("inspect", "--format", "{{.Image}}", *ps) if ps and ids else None
        if got is None or got.returncode:     # nothing runs, or a container vanished meanwhile: look again next time
            return []
        images = json.loads(run("image", "inspect", *ids).stdout or "[]")
        return old_images(images, set(got.stdout.split()), _named_images(root, home), now)

    before = _docker_sizes(docker).get("Build Cache", 0)
    if before:
        yield lambda: run("builder", "prune", "-f", "--filter", "until=48h", timeout=900)
        rep.done("Docker build cache", before - _docker_sizes(docker).get("Build Cache", 0))
    deadline = time.monotonic() + REGISTRY_BUDGET_S
    for i in old():
        if time.monotonic() > deadline:
            break
        # Only what can be downloaded again: the registry must have exactly this image today.
        there = yield lambda i=i: all(run("manifest", "inspect", d, timeout=30).returncode == 0
                                      for d in i["RepoDigests"])
        if there and i["Id"] in {o["Id"] for o in old()}:     # an update may have taken it into use meanwhile
            run("image", "rm", *(t for t in i.get("RepoTags") or [] if "@" not in t), *i["RepoDigests"])
            if run("image", "inspect", i["Id"]).returncode:   # its last tag can take the digest along
                rep.done("old app versions", i.get("Size") or 0)


@contextmanager
def _quiet_box(c):
    """Yields False while an install, update, backup or restore works on the box; else holds them off."""
    from . import maintain, restore_lock
    from .backup import schedule
    with ExitStack() as held:
        try:
            held.enter_context(maintain._lease(Path(c.home)))
            held.enter_context(schedule.lock(SimpleNamespace(home=Path(c.home))))
            free = held.enter_context(restore_lock.no_restore(c.runtipi_root, wait=False))
        except (BlockingIOError, schedule.Busy):
            free = False
        yield free


def _drive(c, step) -> bool:
    """Run a step, holding the box's locks only while it works; False when an update or backup took them."""
    got = None
    while True:
        with _quiet_box(c) as free:
            if not free:
                step.close()
                return False
            try:
                outside = step.send(got)
            except StopIteration:
                return True
        got = outside() if outside else None


def clean(c, now: float, sleep=time.sleep, log=None) -> dict | None:
    """Remove everything on the list; None when the box is busy. One failing step never stops the others."""
    root, home, rep = Path(c.runtipi_root), Path(c.home), Report()
    with _quiet_box(c) as free:
        if not free:
            return None
    for name, step in (("tool caches", _clear_own_caches(rep, sleep)),
                       ("agents' tool caches", _clear_agent_caches(rep, sleep)),
                       ("old browser metrics", _clear_metrics(root, rep)),
                       ("old backup work folders", _clear_backup_work(home, rep, now)),
                       ("old app versions", _clear_docker(root, home, rep, now))):
        try:
            if not _drive(c, step):
                rep.kept[name] = "an update or backup started"
        except Exception as e:  # noqa: BLE001 - said in the notice and the log, tried again next time
            rep.kept[name] = "could not be checked"
            if log:
                log(f"disk space: {name} not cleared ({str(e)[:160]})")
    return rep.public()


# --- the check ----------------------------------------------------------------------------------------------------

def notice(band: int, before: int, disk: dict, rows: list[dict], cleaned: dict | None) -> tuple[str, str]:
    now = disk["percent"]
    if now < band:
        title = f"Your Wizard's disk was {before}% full, now {now}%"
    else:
        title = f"Your Wizard's disk is {'almost full' if band >= 90 else 'filling up'}: {now}%"
    parts = [f"{gb(disk['free_bytes'])} of {gb(disk['total_bytes'])} is free."]
    if cleaned is None:
        parts.append("An update or backup is running, so nothing was cleared yet.")
    elif cleaned["cleared"]:
        parts.append(f"Wizard cleared {gb(cleaned['freed_bytes'])} that apps can download again: "
                     + ", ".join(r["name"] for r in cleaned["cleared"]) + ".")
    if rows:
        parts.append("Biggest: " + ", ".join(f"{r['name']} {gb(r['bytes'])}" for r in rows[:4]) + ".")
    if cleaned and cleaned["kept"]:
        parts.append("Not cleared: " + ", ".join(f"{r['name']} ({r['reason']})" for r in cleaned["kept"]) + ".")
    parts.append("Your own files were not touched.")
    if now >= min(BANDS):
        parts.append("Remove what you no longer need, or ask your Wizard to help you make room.")
    return title, " ".join(parts)


def _give_agents(c, doc: dict | None) -> None:
    """The reading in the Agent Service's own home, for it alone; None takes it away. A Service that runs on the host
    reads the Wizard home's copy."""
    from . import app_rename, inbox_tokens
    from .gateway_keys import RuntipiFiles
    service = inbox_tokens.service_home(Path(c.runtipi_root), home=Path(c.home))
    if service is None or service == Path(c.home):
        return
    files, path = RuntipiFiles(Path(c.runtipi_root)), service / PUBLIC
    if doc is None:
        app_rename._ok(_inside('rm -f "$1"', files._inner(path)), f"remove {path}")
    elif owner := files.stat(service):
        files.write(path, json.dumps(doc).encode(), 0o600, *owner[1:])


def _share(c, doc: dict, log) -> None:
    """The reading for the owner's account and for agents. The warning matters more: a failure is only logged."""
    for put in (lambda: _write(Path(c.home) / PUBLIC, doc), lambda: _give_agents(c, doc)):
        try:
            put()
        except Exception as e:  # noqa: BLE001 - written again at the next check
            if log:
                log(f"disk space: the reading was not saved ({str(e)[:160]})")


def turned_off(c) -> None:
    """The switch went off: no reading for agents, and turning it on later starts from nothing."""
    home = Path(c.home)
    state = home / STATE
    if state in _records or any((home / n).exists() for n in (STATE, PUBLIC)):
        _give_agents(c, None)
        for name in (PUBLIC, LOCK, STATE):
            (home / name).unlink(missing_ok=True)
        _records.pop(state, None)


def _notify(c, title: str, message: str, priority: str) -> bool:
    from .app_updates import _notify as send
    return send(c, title, message, priority=priority, required=True)


def check(c, now: float | None = None, force: bool = False, notify=_notify, sleep=time.sleep, log=None) -> dict:
    """One look at the disk; cleans, measures and tells the owner as the module text says."""
    from . import feature_switches
    on = feature_switches.state(SWITCH, c.home)
    if on is None:
        return {"state": "unknown", "reason": "the switch could not be read"}
    if not on:
        turned_off(c)
        return {"state": "off"}
    with ExitStack() as held:
        try:
            fcntl.flock(held.enter_context(open(Path(c.home) / LOCK, "a")), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "running"}
        except OSError:              # too full for even an empty file: the warning goes out without the lock
            pass
        return _check(c, time.time() if now is None else now, force, notify, sleep, log)


def _check(c, now: float, force: bool, notify, sleep, log) -> dict:
    record = Path(c.home) / STATE
    st = _recall(record)
    disk, dev = fullest(c)
    band = next((b for b in BANDS if disk["percent"] >= b), 0)
    told, waiting_notice = st.get("told", 0), st.get("notice")
    while told and disk["percent"] < told - REARM:
        told = next((b for b in BANDS if b < told), 0)
    if waiting_notice and (now - waiting_notice["at"] >= NOTICE_KEEP_S
                           or abs(disk["percent"] - waiting_notice["percent"]) > REARM):
        waiting_notice, told = None, 0        # never delivered and no longer true: whatever holds now is news again
    crossed = band > told
    since = (st.get("since") or now) if crossed else None

    cleaned, busy = None, False
    if band and (crossed or force or now - st.get("cleaned_at", 0) >= CLEAN_EVERY_S[band]):
        before, cleaned = disk, clean(c, now, sleep, log)
        busy = cleaned is None
        if not busy:
            disk, dev = fullest(c)
            cleaned = {"at": _stamp(now), "freed_bytes": max(0, before["used_bytes"] - disk["used_bytes"]), **cleaned}
            st["cleaned"] = cleaned
        st["cleaned_at"] = 0 if busy else now
    tell = crossed and (not busy or force or now - since >= BUSY_WAIT_S)

    if cleaned or force or tell or now - st.get("measured_at", 0) >= MEASURE_EVERY_S \
            or abs(disk["percent"] - st.get("measured_percent", 0)) >= MEASURE_MOVED:
        try:
            st["folders"] = folders(c, disk, dev)[:15]
        except Exception as e:  # noqa: BLE001 - a slow disk, say: the reading and the notice go without
            st["folders"] = []
            if log:
                log(f"disk space: folders not measured ({str(e)[:160]})")
        st.update(measured_at=now, measured_percent=disk["percent"])
    if tell:
        title, text = notice(band, before["percent"], disk, st["folders"], cleaned)
        waiting_notice = {"title": title, "text": text, "priority": "high" if band >= 90 else "default",
                          "percent": disk["percent"], "at": now}
        told, since = band, None
    st.update(at=now, told=told, since=since, notice=waiting_notice)
    _remember(record, st)

    doc = {"schema": SCHEMA, "checked_at": _stamp(now), "warn_at": sorted(BANDS), **disk, "folders": st["folders"],
           "measured_at": _stamp(st["measured_at"]), **({"cleaned": st["cleaned"]} if "cleaned" in st else {})}
    _share(c, doc, log)
    out = {"state": "busy" if busy else "ok", **doc, "cleaned_now": cleaned}
    if waiting_notice:
        out["notified"] = notify(c, waiting_notice["title"], waiting_notice["text"], waiting_notice["priority"])
        if out["notified"]:
            _remember(record, {**st, "notice": None})
        if log:
            log(f"disk space: {waiting_notice['title']}"
                + ("" if out["notified"] else " (Notifications didn't take it; trying again at the next check)"))
    return out


def start_watch(c, every: float = WATCH_EVERY_S, first: float = 60.0) -> None:
    def loop():
        time.sleep(first)
        while True:
            try:
                check(c, log=lambda m: print(m, flush=True))
            except Exception as e:  # noqa: BLE001 - keep watching
                print(f"note: disk space not checked ({str(e)[:160]})", flush=True)
            time.sleep(every)
    if sys.platform.startswith("linux"):
        threading.Thread(target=loop, name="disk-space-watch", daemon=True).start()


def command(c, run_check: bool, as_json: bool) -> int:
    """`wam disk space`: the reading now, changing nothing; `--check`: what the watch does, now."""
    if run_check:
        doc = check(c, force=True, log=lambda m: print(m, file=sys.stderr))
    else:
        disk, dev = fullest(c)
        doc = {"schema": SCHEMA, **disk, "folders": folders(c, disk, dev)[:15]}
    if as_json:
        print(json.dumps(doc, indent=2))
    elif "percent" not in doc:
        why = {"off": f"The switch {SWITCH} is off, so nothing was checked or cleared.",
               "running": "A disk space check is already running."}
        print(why.get(doc["state"]) or f"Not checked: {doc['reason']}.")
    else:
        print(f"The disk is {doc['percent']}% full: {gb(doc['free_bytes'])} of {gb(doc['total_bytes'])} free.")
        for r in doc["folders"]:
            print(f"  {gb(r['bytes']):>8}  {r['name']}")
        done = doc.get("cleaned_now")
        if done:
            print(f"Cleared {gb(done['freed_bytes'])}: " + (", ".join(r["name"] for r in done["cleared"]) or "nothing"))
            for r in done["kept"]:
                print(f"Not cleared: {r['name']} ({r['reason']})")
        elif run_check:
            print("Nothing was cleared: an update, a backup or a restore is running." if doc["state"] == "busy"
                  else f"Nothing to do: caches are cleared from {min(BANDS)}% full.")
    return 0
