"""What is running on this box, by kind, with names an owner recognises.

Kinds and the release impact (update_impact level) that stops each:
  agent    chat replies, agent turns, sub-agents, scheduled runs, kanban cards       a chat reply: service; else: hermes
  task     background processes the agent started; App Manager jobs                  agent's: hermes; ours: service
  unknown  a source that couldn't be read: never read as idle                         hermes

Services (servers meant to keep running) are not listed here: an update never waits for them (plan Phase 7).
Every reader is read-only and cheap; inventory() is what `wam work` prints and update decisions use.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

LEVELS = ("none", "ui", "service", "hermes", "os")


def _candidates(home: Path | None) -> list[Path]:
    """Where this box's Hermes data can be, most specific first."""
    from .updates import _home
    h = _home(home)
    out = []
    if os.environ.get("HERMES_HOME"):
        out.append(Path(os.environ["HERMES_HOME"]))
    try:
        al = json.loads((h / "alongside.json").read_text())
        if isinstance(al, dict) and al.get("hermes_home"):
            out.append(Path(al["hermes_home"]))
    except (OSError, ValueError):
        pass
    root = Path(os.environ.get("RUNTIPI_ROOT", Path.home() / "runtipi")).expanduser()
    # Not glob("*/hermes-agent/data"): it drops a folder (or a link into one) this account may not enter.
    out += [store / "hermes-agent" / "data" for store in sorted((root / "app-data").glob("*"))]
    out.append(Path.home() / ".hermes")
    return [c.expanduser() for c in out]


def _holds_hermes(folder: Path) -> bool | None:
    """Whether Hermes data is in `folder`; None when this account may not look. Never Path.exists(): for a folder it
    may not enter that raises or, from Python 3.14, says "not there", which would read as idle."""
    locked = False
    for name in ("state.db", "gateway_state.json"):
        try:
            os.stat(folder / name)
            return True
        except PermissionError:
            locked = True
        except OSError:
            pass
    return None if locked else False


def _homes(home: Path | None) -> list[Path]:
    return [c for c in _candidates(home) if _holds_hermes(c) is not False]


def hermes_home(home: Path | None = None) -> Path | None:
    """This box's Hermes data: HERMES_HOME, an alongside box's hermes_home, the Runtipi hermes-agent app's data
    (fresh boxes, the Mac VM), else ~/.hermes. None when none of them exists. Also a folder this account can't read
    (the container's user owns it: rootless Docker, separate accounts); read it through `_agent`."""
    return next(iter(_homes(home)), None)


def _item(kind: str, name: str, source: str, stops_at: str, since: float | None = None, **extra) -> dict:
    return {"kind": kind, "name": name, "source": source, "stops_at": stops_at, "since": since, **extra}


def _unknown(source: str, why: str) -> dict:
    return _item("unknown", f"Couldn't read {source}", source, "hermes", why=why)


def _db(path: Path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3))


def _has(db, table: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _short(command: str | None, cwd: str | None = None, limit: int = 60) -> str:
    """A background command as a name: the command line cut short (secrets usually sit in env, not argv; the full
    command is never shown beyond `limit`), plus the folder it runs in."""
    text = " ".join(str(command or "").split())
    text = text if len(text) <= limit else text[: limit - 1] + "…"
    where = Path(cwd).name if cwd else ""
    return f"{text} (in {where})" if where else text


def agent_service(home: Path | None) -> list[dict]:
    from . import updates
    service = updates.service_origin(home)
    if not service:
        return []
    state = updates.busy(service)
    if state is None:
        return [_unknown("the Agent Service", "its /wizard/health queue didn't answer")]
    return [_item("agent", "A chat reply", "agent-service", "service")] if state else []


def gateway(hh: Path) -> list[dict]:
    p = hh / "gateway_state.json"
    if not p.exists():
        return []
    try:
        st = json.loads(p.read_text())
    except (OSError, ValueError):
        return [_unknown("Hermes gateway state", "unreadable")]
    work = st.get("active_work")
    if not work:
        return []
    return [_item("agent", "Hermes is working", "gateway", "hermes", detail=str(work)[:200])]


def state_db(hh: Path, now: float) -> list[dict]:
    p = hh / "state.db"
    if not p.exists():
        return []
    out = []
    try:
        with _db(p) as db:
            titles = _has(db, "sessions")
            if _has(db, "session_turn_leases"):
                for conv, acquired in db.execute(
                        "SELECT conversation_id, acquired_at FROM session_turn_leases WHERE expires_at > ?", (now,)):
                    title = None
                    if titles:
                        row = db.execute("SELECT title FROM sessions WHERE id=?", (conv,)).fetchone()
                        title = row[0] if row else None
                    out.append(_item("agent", f"Replying in “{title}”" if title else "Replying in a chat",
                                     "turn", "hermes", acquired))
            if _has(db, "async_delegations"):
                for _id, dispatched in db.execute("SELECT delegation_id, dispatched_at FROM async_delegations "
                                                  "WHERE state IN ('pending','running')"):
                    out.append(_item("agent", "A helper agent", "delegation", "hermes", dispatched))
    except (OSError, sqlite3.Error) as e:
        return [_unknown("Hermes state.db", str(e))]
    return out


def cron(hh: Path) -> list[dict]:
    p = hh / "cron/executions.db"
    if not p.exists():
        return []
    names = {}
    try:
        jobs = json.loads((hh / "cron/jobs.json").read_text())
        names = {j.get("id"): j.get("name") or j.get("id") for j in (jobs.get("jobs") or []) if isinstance(j, dict)}
    except (OSError, ValueError, AttributeError):
        pass
    try:
        with _db(p) as db:
            if not _has(db, "executions"):
                return []
            rows = db.execute("SELECT job_id, started_at FROM executions "
                              "WHERE status IN ('claimed','running') AND finished_at IS NULL").fetchall()
    except (OSError, sqlite3.Error) as e:
        return [_unknown("Hermes scheduled jobs", str(e))]
    return [_item("agent", f"Scheduled job “{names.get(job) or job}”", "cron", "hermes", None, started=started)
            for job, started in rows]


def kanban(hh: Path) -> list[dict]:
    p = hh / "kanban.db"
    if not p.exists():
        return []
    try:
        with _db(p) as db:
            if not _has(db, "tasks"):
                return []
            rows = db.execute("SELECT title FROM tasks WHERE status='running'").fetchall()
    except (OSError, sqlite3.Error) as e:
        return [_unknown("Hermes kanban", str(e))]
    return [_item("agent", f"Task “{title}”", "kanban", "hermes") for (title,) in rows]


def processes(hh: Path) -> list[dict]:
    """Background processes the agent started (Hermes' process checkpoint, rewritten as they start and end).
    They run inside the Hermes engine, so anything that restarts Hermes stops them."""
    p = hh / "processes.json"
    if not p.exists():
        return []
    try:
        entries = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return [_unknown("Hermes background processes", "processes.json unreadable")]
    out = []
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict) or not e.get("pid") or e.get("exited"):
            continue
        out.append(_item("task", _short(e.get("command"), e.get("cwd")), "process", "hermes", e.get("started_at"),
                         session=e.get("session_id")))
    return out


_READ = ("state.db", "state.db-wal", "state.db-shm", "gateway_state.json", "processes.json", "kanban.db",
         "cron/executions.db", "cron/jobs.json")


def _closed(hh: Path, others: bool) -> bool:
    """True when this account may not read one of the files the readers above need. `others`: also when another user
    owns one; SQLite can't read such a database reliably even when it is world-readable (it wants to write its -shm)."""
    for name in _READ:
        try:
            st = os.stat(hh / name)
        except PermissionError:
            return True
        except OSError:
            continue
        if not os.access(hh / name, os.R_OK) or (others and st.st_uid != os.getuid()):
            return True
    return False


def _agent_items(hh: Path, now: float) -> list[dict]:
    return gateway(hh) + state_db(hh, now) + cron(hh) + kanban(hh) + processes(hh)


def _wrote(hh: Path) -> float | None:
    """When Hermes last wrote a message, reply or scheduled job (state.db and its write-ahead log). An empty log is no
    write: SQLite leaves one behind when somebody, like the readers above, only looks."""
    stamps = []
    for name in ("state.db", "state.db-wal"):
        try:
            st = (hh / name).stat()
        except OSError:
            continue
        if name == "state.db" or st.st_size:
            stamps.append(st.st_mtime)
    return max(stamps) if stamps else None


def _gateway_doc(hh: Path) -> dict | None:
    try:
        doc = json.loads((hh / "gateway_state.json").read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def report(hh: Path, now: float) -> dict:
    """Everything read from Hermes' data in one go. work_engine.py runs this file's readers inside the agent's
    container when the host account can't read the folder, so they use only the standard library."""
    wrote = _wrote(hh)     # before the databases are opened
    return {"items": _agent_items(hh, now), "wrote": wrote, "gateway": _gateway_doc(hh)}


def _agent(home: Path | None, now: float, max_age: float = 10) -> tuple[Path | None, dict | None]:
    """(folder, None) when this account reads the agent's data itself, (None, report) when its container did or
    nobody could (one `unknown` item), (None, None) when there is no agent data or its container isn't running."""
    from . import work_engine
    first = hermes_home(home)
    # The next folder counts only when the first one's agent isn't running (left over from an earlier setup).
    for hh in [first, *(h for h in _homes(home) if h != first)] if first else []:
        if not _closed(hh, others=work_engine.is_engine_home(hh)):
            return hh, None
        try:
            rep = work_engine.read(hh, now, max_age)
        except work_engine.Unreadable as e:
            return None, {"items": [_unknown("the agent's running work", str(e)[:200])], "wrote": None,
                          "gateway": None}
        if rep is not None:
            return None, rep
    return None, None


def last_write(home: Path | None, now: float | None = None) -> float | None:
    hh, rep = _agent(home, time.time() if now is None else now)
    return _wrote(hh) if hh else (rep or {}).get("wrote")


def gateway_state(home: Path | None, now: float | None = None) -> dict | None:
    hh, rep = _agent(home, time.time() if now is None else now)
    return _gateway_doc(hh) if hh else (rep or {}).get("gateway")


def _held(lock: Path) -> bool:
    """True while another process holds this flock (never creates the file)."""
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def manager_jobs(home: Path | None) -> list[dict]:
    from . import updates
    h = updates._home(home)
    out = []
    if updates.install_state(home) == "running":
        out.append(_item("task", "WizardOS update", "installer", "service"))
    # Not maintenance.lock: nightly maintenance is what starts a Linux box's Automatic update. `wam backup` keeps its
    # lock elsewhere (follow-up: list a running backup too).
    for lock, name in (("app-updates.lock", "App updates"), ("hermes-update.lock", "Hermes update"),
                       ("app-rename.lock", "Renaming an app")):
        if _held(h / lock):
            out.append(_item("task", name, lock, "service"))
    return out


_cache: dict = {}


def inventory(home: Path | None = None, now: float | None = None, max_age: float = 10) -> list[dict]:
    """Everything running, newest reading at most `max_age` seconds old."""
    now = time.time() if now is None else now
    key = str(home)
    hit = _cache.get(key)
    if hit and now - hit[0] < max_age:
        return hit[1]
    items = agent_service(home) + manager_jobs(home)
    hh, rep = _agent(home, now, max_age)
    items += _agent_items(hh, now) if hh else (rep or {}).get("items") or []
    _cache[key] = (now, items)
    return items


def blocking(items: list[dict], interrupts: str | None) -> list[dict]:
    """The items an update that stops `interrupts` would cut off (unknown counts as hermes)."""
    if not interrupts or interrupts == "none":
        return []
    level = LEVELS.index(interrupts) if interrupts in LEVELS else LEVELS.index("hermes")
    return [i for i in items if LEVELS.index(i.get("stops_at", "hermes")) <= level]
