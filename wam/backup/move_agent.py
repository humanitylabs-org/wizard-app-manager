"""`wam backup move-agent`: after a switch from alongside to standard on the same box, bring the host Hermes' own data
into the container main agent (docs/alongside-to-standard.md, #1853).

`export` + `import` did this by copying the whole Wizard three times, although in an in-place switch the apps, the
Wizard home and Files never move. Here only the Hermes home is read, and it is written once:
 1. list     stock `hermes backup` names its files (its own excludes); the databases are read through one read
             transaction each, so the host Hermes may still run. The host's files are never changed or deleted.
 2. copy     straight into <wizard home>/restores/<stamp>/agent-stage, without per-machine entries. A disk that can
             share blocks (btrfs, xfs) shares them. Never hard links: both agents would then write the same files.
 3. swap     the container agent is stopped, its own entries are renamed into before/, the copy is renamed in.
 4. one copy this box's Wizard wiring is put back, messaging is off and cron paused, as after an import.
The journal is an import's, so `wam backup undo` and `wam backup activate` work on it as they do there.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import shutil
import stat
import tempfile
import time
import zipfile

from .. import restore_lock
from . import agents as agentlib, capture, filesystem as datafs, host_schedules, restore
from .box import (DEFER_FILE_MARK, MAIN_AGENT, MAIN_APP, STORE, Agent, Box, hermes_backup_argv, host_main_agent_home, human,
                  log)
from .filesystem import Path
from .restore import MARGIN, RestoreError

KIND = "agent-move"
STAGE = "agent-stage"
FICLONE = 0x40049409                       # linux/fs.h: share the source file's blocks
EXTERNAL = "_external/"                    # stock Hermes: memory-provider files kept outside the Hermes home
# What stock `hermes import` leaves to the machine it runs on, in the home and in each profile.
RUNTIME_NAMES = {"gateway_state.json", "gateway.pid", "cron.pid", "gateway.lock", "processes.json"}


def source_home(box: Box, given: str | None = None) -> Path:
    """The host Hermes this box ran alongside: named by the caller, noted by `wam alongside --off`, or the default."""
    from .. import alongside_off
    home = given or alongside_off.host_hermes(box.home) or host_main_agent_home(box.env)
    if not home or not (Path(home).expanduser() / "config.yaml").is_file():
        raise RestoreError(f"no host Hermes to move{f' at {home}' if home else ''}: name it with --hermes-home DIR")
    return Path(home).expanduser().absolute()


def _check(box: Box, src: Path) -> Agent:
    if box.mode() == "alongside":
        raise RestoreError("this box still runs alongside the host Hermes: run `wam alongside --off && wam bootstrap` "
                           "first")
    target = next((a for a in box.agents(box.installed()) if a.main), None)
    if target is None:
        raise RestoreError(f"this box has no container main agent yet ({MAIN_APP}): run `wam bootstrap` first")
    if src.resolve() == target.home.resolve():
        raise RestoreError(f"{src} already is the container main agent's home")
    restore.check_can_import(box)
    try:
        _, last = restore.last_restore(box)
    except RestoreError:
        last = {}
    if last.get("kind") == KIND and last.get("status") == "restored":
        raise RestoreError("the host Hermes was already moved into this box's main agent. `wam backup undo` takes that "
                           "back (with everything said to it since); then it can be moved again")
    if datafs.stat(target.home).st_dev != datafs.stat(box.home).st_dev:
        raise RestoreError(f"{box.home} and {target.home} are on different disks, so the old and new agent data can't "
                           "be swapped safely: use `wam backup export` and `wam backup import`")
    return target


def _sweep(box: Box) -> None:
    """Copies left by a move that was killed before it changed anything (no journal yet)."""
    root = box.home / "restores"
    for d in root.iterdir() if root.is_dir() else []:
        if (d / STAGE).is_dir() and not (d / "journal.json").exists():
            datafs.rmtree(d, ignore_errors=True)


def _entries(box: Box, src: Agent, z: zipfile.ZipFile) -> tuple[list, list]:
    """What crosses, from the archive `hermes backup` wrote: [(rel, member, its file on disk | None)] and the names
    left out. The member itself holds the content only when this Hermes could not just name its files."""
    infos = [i for i in z.infolist() if not i.is_dir()]
    prefix = agentlib.zip_prefix([i.filename for i in infos])
    keep, left = [], []
    for i in infos:
        rel = i.filename[len(prefix):]
        external = rel.startswith(EXTERNAL)
        rel = rel[len(EXTERNAL):] if external else rel
        if not rel or "\\" in rel or "\x00" in rel or any(p in ("", ".", "..") for p in rel.split("/")):
            raise RestoreError(f"unsafe path in the agent's file list: {i.filename[:120]}")
        if agentlib.keep_in_place(rel) or rel.rsplit("/", 1)[-1] in RUNTIME_NAMES \
                or stat.S_ISLNK(i.external_attr >> 16):
            left.append(rel)
            continue
        path = None
        if i.comment.startswith(DEFER_FILE_MARK):
            named = i.comment[len(DEFER_FILE_MARK):].decode("utf-8", "surrogateescape")
            path = Path(named) if external else capture._home_file(src, named)
        keep.append((rel, i, path))
    if not any(rel == "config.yaml" for rel, _, _ in keep):
        raise RestoreError("the host Hermes' file list has no config.yaml; nothing was changed")
    return keep, left


def _clone(src: Path, dst: Path) -> bool:
    """Make dst share src's blocks. False when this disk can't (ext4, or two disks)."""
    with open(src, "rb") as s, open(dst, "wb") as d:
        try:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
            return True
        except OSError as e:
            if e.errno in (errno.EOPNOTSUPP, errno.EXDEV, errno.EINVAL, errno.ENOTTY, errno.ENOSYS):
                return False
            raise


def _can_clone(files: list[Path], folder: Path) -> bool:
    probe = folder / ".clone-probe"
    try:
        return bool(files) and _clone(files[0], probe)
    except OSError:
        return False
    finally:
        probe.unlink(missing_ok=True)


def _sized(keep: list, left: list, named: dict, dbs) -> list:
    """[(rel, member, its file | None, its database's stream name | None, bytes)] of what is still there to copy."""
    out = []
    for rel, i, path in keep:
        db = named[i.filename][1] if i.filename in named else None
        if db:
            got = dbs.sizes.get(db)
            if got == "gone":
                continue                   # deleted since it was listed: nothing to keep
            if not isinstance(got, dict):
                raise RestoreError(f"no readable copy of the host Hermes' {rel}; nothing was changed")
            size = int(got["size"])
        elif path is not None:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode):
                left.append(rel)
                continue
            size = st.st_size
        else:
            size = i.file_size
        out.append((rel, i, path, db, size))
    return out


def _copy_in(box: Box, src: Agent, stage: Path, work: Path) -> dict:
    """List the host Hermes with its own `hermes backup`, check the room its copy really takes, then copy."""
    archive = work / "agent.zip"
    sizes = capture._agent_sizes(src.home)
    names_only = hermes_backup_argv(Path(box.runner.host_binary()).resolve()) is not None
    # A Hermes whose launcher wam can't extend writes its whole archive first, not just the names.
    room = capture._stream_need([src], {src.id: sizes}, []) + (0 if names_only else sizes["raw"])
    restore._budget(box, [(work, room, "listing the host Hermes' files")])
    log(f"listing what {src.home} holds")
    box.runner.backup(src, archive, defer_dbs=True, defer_files=0)
    dbs = None
    try:
        with zipfile.ZipFile(archive) as z:
            keep, left = _entries(box, src, z)
            named = capture._deferred_dbs(src, [i for _, i, _ in keep])
            if named:
                dbs = box.runner.stream_dbs(src, list(named.values()), work)
            sized = _sized(keep, left, named, dbs)
            shared = _can_clone([p for _, _, p, _, n in sized if p is not None and n], stage)
            total = sum(n for *_, n in sized)
            writes = sum(n for _, _, p, _, n in sized if p is None or not shared) + 4096 * len(sized)
            restore._budget(box, [(stage, writes + MARGIN, "the main agent's copy")])
            log(f"copying {len(sized)} files, {human(total)}" + (" (sharing the disk's blocks)" if shared else ""))
            # Databases in a rollback journal first: their writers wait for the read lock.
            sized.sort(key=lambda e: 0 if e[3] and not dbs.sizes[e[3]].get("wal") else 1)
            for rel, i, path, db, _ in sized:
                dst = stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if path is not None:
                    try:
                        if not (shared and _clone(path, dst)):
                            shutil.copyfile(path, dst, follow_symlinks=False)
                        shutil.copystat(path, dst, follow_symlinks=False)
                    except FileNotFoundError:
                        dst.unlink(missing_ok=True)
                    continue
                with contextlib.closing(dbs.open(db) if db else z.open(i)) as r, open(dst, "wb") as w:
                    shutil.copyfileobj(r, w, 1 << 20)
                os.chmod(dst, 0o600 if db else ((i.external_attr >> 16) & 0o777) or 0o600)
    finally:
        if dbs is not None:
            dbs.close()
    return {"files": len(sized), "bytes": total, "written": writes, "shared_blocks": shared, "left_out": len(left)}


def _active(stage: Path) -> dict:
    def read(rel: str) -> bytes | None:
        p = stage / rel
        return p.read_bytes() if p.is_file() else None
    return agentlib.active_of_home(read, {p.name for p in stage.glob("profiles/*")})


def _hand_over(box: Box, target: Agent, stage: Path) -> None:
    """The copy belongs to this login; the container agent runs as whoever wrote its own config."""
    from .. import alongside_off
    own = target.home / "config.yaml"
    st = datafs.stat(own if own.is_file() else target.home)
    uid = box.runner.container_owner(os.getuid(), os.getgid())[0]
    to = box.runner.container_owner(st.st_uid, st.st_gid)
    try:
        alongside_off.give([stage], {"from": str(uid), "to": f"{to[0]}:{to[1]}"}, [box.appdata.image()],
                           "could not hand the copied files to the main agent")
    except SystemExit as e:
        raise RestoreError(f"{e.code}. Nothing was changed") from None


@datafs.with_access
def move(box: Box, hermes_home: str | None = None, *, yes: bool = False, confirm=None) -> dict:
    t0 = time.time()
    home = source_home(box, hermes_home)
    target = _check(box, home)
    src = Agent(MAIN_AGENT, True, home, "host")
    if not yes and not (confirm and confirm(home, target)):
        return {"ok": False, "error": "not confirmed: nothing was changed (pass --yes to move without asking)"}
    _sweep(box)
    r = restore._Restore(box)
    stage = r.root / STAGE
    try:
        stage.mkdir(parents=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="move-agent-", dir=box.work_dir()) as work:
            copied = _copy_in(box, src, stage, Path(work))
        host_schedules.resume_copy(box, home, stage)
        active = _active(stage)
        _hand_over(box, target, stage)
    except BaseException:
        restore.discard(r)
        raise
    try:
        with restore._replacing(box) as hold:
            rep = _replace(box, r, target, home, active, hold)
    except restore_lock.RestoreBusy as e:
        restore.discard(r)
        raise RestoreError(str(e)) from None
    res = {"ok": True, "stamp": r.stamp, "from": str(home), "app": f"{MAIN_APP}:{STORE}", "copied": copied,
           "agent": rep, "active_before": active, "seconds": round(time.time() - t0, 1),
           "host_gateway_runs": bool(restore._original_gateway(box, r.journal["manifest"], KIND)),
           "undo": "wam backup undo", "activate": "wam backup activate --old-is-off"}
    r.journal["receipt"] = res
    r.journal["status"] = "restored"
    r.save()
    return res


def _replace(box: Box, r, target: Agent, home: Path, active: dict, hold) -> dict:
    r.journal.update({
        "kind": KIND, "status": "setting-aside", "started_at": int(time.time()), "move_journal_version": 1,
        "installed_before": {target.urn: {"status": box.app_status(target.urn)}},
        "agents": {MAIN_AGENT: {"home": str(target.home), "runtime": target.runtime, "urn": target.urn,
                                "existed": True, "folder": None, "main": True}},
        # what `activate` reads of an import's backup: made on this very box, by its host Hermes
        "manifest": {"name": capture.box_name(box), "apps": [],
                     "agents": [Agent(MAIN_AGENT, True, home, "host").describe()],
                     "source": {**box.source(), "mode": "alongside", "hermes_home": str(home)},
                     "active": {"agents": {MAIN_AGENT: active}}}})
    r.save()
    restore._write_json(box.home / "restores" / "last.json", {"stamp": r.stamp})
    try:
        return _swap(box, r, target, r.root / STAGE, hold)
    except BaseException as e:
        r.journal.update({"status": "failed", "error": str(e)[:500]})
        r.save()
        raise RestoreError(f"the move stopped part way: {e}. The main agent's own data is kept in {r.root / 'before'}; "
                           "run `wam backup undo` to put it back") from e


def _swap(box: Box, r, target: Agent, stage: Path, hold) -> dict:
    was = restore._stop_agent(box, target, box.installed())
    r.journal["stopped_agents"] = [MAIN_AGENT] if was else []
    detail: dict = {}
    r.journal["digest_before"] = restore.agent_digest(target, detail)
    restore._write_json(r.root / "digest-before.json", detail)
    r.save()
    area = f"agent:{MAIN_AGENT}"
    before = r.root / "before" / "agents" / MAIN_AGENT / "home"
    for rel in agentlib.movable_entries(target.home):
        restore._aside(r, area, target.home / rel, before / rel)
    r.step(kind="set_aside", area=area)
    r.journal["status"] = "applying"
    r.save()
    for rel in agentlib.movable_entries(stage):
        restore._move(stage / rel, target.home / rel)
    datafs.rmtree(stage, ignore_errors=True)
    # this box's wiring wins over the host's settings, messaging off, cron paused (as after an import)
    rep = {"replaced_env_keys": agentlib.env_merge(target.home, agentlib.wizard_env_lines(before))}
    wiring = agentlib.wizard_wiring(before)
    rep.update(agentlib.in_every_home(box.runner, target, agentlib.POST_IMPORT, wiring))
    rep["notes"] = agentlib.profile_notes(MAIN_AGENT, rep, agentlib.NOT_PAUSED)
    r.step(kind="agent_imported", agent=MAIN_AGENT)
    hold.release()                         # the data is in place: the watches may give the agent its networks again
    restore._start_agent(box, target)
    rep["status"] = box.wait_status(target.urn, {"running"}, timeout=600)
    if rep["status"] != "running":
        raise RestoreError(f"the main agent did not start with the moved data (status {rep['status']})")
    return rep
