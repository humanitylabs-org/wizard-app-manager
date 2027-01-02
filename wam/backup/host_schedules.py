"""After a switch from alongside to standard the same schedules exist twice: in the container agent, which runs them
from `activate` on, and in the host Hermes they were copied from. When the host gateway started again, later, it caught
up on every run it had missed (wizard-os#2081). So `activate` first pauses them in the host Hermes' own files, in every
profile: whatever starts there later finds nothing to run.

What each one was before is kept in the restore's journal (KEY). `wam backup undo` and `wam alongside` give it back.
`settle` does the same later for a box that switched before this existed, and for a run that was cut off.
The files are written directly, not by the host's `hermes`: it may be broken or half removed by now.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .box import Box, host_main_agent_home

KEY = "host_schedules"
REASON = "Your Wizard's own agent runs this schedule now. `wam backup undo` gives it back to this Hermes."
FIELDS = ("enabled", "state", "paused_at", "paused_reason")
LOCK_WAIT = 30


def original_home(box: Box, manifest: dict, kind: str | None = None) -> str | None:
    """The host Hermes home this restore's main agent came from, when it is on this very box (alongside -> standard,
    #1839). A Hermes that has nothing to do with the restore is never named."""
    from .capture import box_name
    from .move_agent import KIND
    src = manifest.get("source") or {}
    if src.get("mode") != "alongside":
        return None
    if kind != KIND and (manifest.get("name") != box_name(box)
                         or (src.get("paths") or {}).get("wizard_home") != str(box.home)):
        return None
    return src.get("hermes_home") or host_main_agent_home(box.env)


def _folder(box: Box, home: str) -> Path:
    """Where that home is now: later updates set it aside (wam/host_leftovers.py)."""
    from .. import host_leftovers
    h = host_leftovers.load(box.home).get("hermes") or {}
    aside = h.get("aside")
    return Path(aside) if aside and h.get("path") == home and os.path.isdir(aside) else Path(home)


@contextlib.contextmanager
def _locked(cron: Path):
    """Hermes' own lock around every change of jobs.json."""
    with open(cron / ".jobs.lock", "a+") as f:
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise OSError(f"{cron / 'jobs.json'} is in use by the Hermes there") from None
                time.sleep(0.1)
        yield


def _read(path: Path) -> tuple[object, list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8-sig"), strict=False)
    rows = data.get("jobs") if isinstance(data, dict) else data
    return data, [j for j in rows if isinstance(j, dict)] if isinstance(rows, list) else []


def _write(path: Path, data) -> None:
    """In one step, and with the file's old date: this is not something the owner added (host_leftovers.added_since)."""
    path = path.resolve()
    st = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".jobs_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, st.st_mode & 0o777)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _id(job: dict) -> str:
    return str(job.get("id") or job.get("job_id") or job.get("name") or "")


def _time(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _would_run(job: dict) -> bool:
    return bool(job.get("enabled", True)) and job.get("state") not in ("paused", "completed") \
        and not job.get("paused_at")


def retire(box: Box, j: dict, save, before: float | None = None) -> int:
    """Pause what the host Hermes would still run; `before`: only what was made before then. Returns how many."""
    home = original_home(box, j.get("manifest") or {}, j.get("kind"))
    if not home:
        return 0
    folder, count = _folder(box, home), 0
    rec = j.setdefault(KEY, {"home": home, "files": {}})
    for path in [folder / "cron/jobs.json", *sorted(folder.glob("profiles/*/cron/jobs.json"))]:
        if not path.is_file():
            continue
        with _locked(path.parent):
            data, rows = _read(path)
            on = [r for r in rows if _would_run(r) and not (before and (_time(r.get("created_at")) or 0) > before)]
            if not on:
                continue
            # noted before the change, so a run that is cut off can still be taken back
            rec["files"].setdefault(path.relative_to(folder).as_posix(), {}).update(
                {_id(r): {k: r[k] for k in FIELDS if k in r} for r in on})
            save()
            for r in on:
                r.update(enabled=False, state="paused", paused_at=datetime.now(timezone.utc).isoformat(),
                         paused_reason=REASON)
            _write(path, data)
            count += len(on)
    rec["done"] = True
    save()
    return count


def _resume(path: Path, was: dict) -> None:
    """Every schedule `retire` paused is again what it was. One the owner changed there since stays as he left it."""
    if not path.is_file():
        return
    with _locked(path.parent):
        data, rows = _read(path)
        mine = [r for r in rows if _id(r) in was and r.get("paused_reason") == REASON]
        for r in mine:
            for k in FIELDS:
                r.pop(k, None)
            r.update(was[_id(r)])
            # A time that passed meanwhile was the container agent's run. Without one Hermes takes the next.
            if (r.get("schedule") or {}).get("kind") in ("cron", "interval") \
                    and (_time(r.get("next_run_at")) or 0) < time.time():
                r["next_run_at"] = None
        if mine:
            _write(path, data)


def give_back(box: Box, j: dict, save) -> None:
    rec = j.get(KEY)
    if not rec:
        return
    folder = _folder(box, rec["home"])
    for rel, was in rec["files"].items():
        _resume(folder / rel, was)
    del j[KEY]
    save()


def _journals(box: Box) -> list[tuple[Path, dict]]:
    out = []
    for p in sorted((Path(box.home) / "restores").glob("*/journal.json")):
        with contextlib.suppress(OSError, ValueError):
            j = json.loads(p.read_text())
            if isinstance(j, dict):
                out.append((p, j))
    return out


def resume_copy(box: Box, home: Path, stage: Path) -> None:
    """A new copy of a host Hermes that an earlier switch paused: in the copy they are what they were, so `activate`
    knows which ones to start. The host's own stay paused."""
    for _, j in _journals(box):
        rec = j.get(KEY) or {}
        if rec.get("home") == str(home):
            for rel, was in rec["files"].items():
                _resume(Path(stage) / rel, was)


def settle(box: Box, host_runs: bool | None = None) -> None:
    """Every update and every night, and when alongside mode goes on (`host_runs`) or off: the schedules belong to
    the agent this box uses now."""
    from .restore import _write_json
    host_runs = box.mode() == "alongside" if host_runs is None else host_runs
    journals = _journals(box)
    # Only the newest switch says who runs them: a new copy that waits for `activate` leaves them to the host.
    newest = next((p for p, j in reversed(journals) if j.get("status") == "restored"
                   and original_home(box, j.get("manifest") or {}, j.get("kind"))), None)
    for p, j in journals:
        def save(p=p, j=j):
            _write_json(p, j)
        if host_runs or j.get("status") == "undone":
            give_back(box, j, save)
        elif p == newest and j.get("activated_at") and not (j.get(KEY) or {}).get("done"):
            retire(box, j, save, before=j["activated_at"])
