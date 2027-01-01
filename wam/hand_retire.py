"""Hand-written app overrides on a standard box: retired by the update when the app runs without them (#1919).

wam/hand_overrides.py knows three hand-written overrides and only lists every other one, for the owner's agent to
retire. On a standard box that agent runs in a container and can't reach these files, so they stayed forever and the
update's readback failed on them. Here the update does it, one app at a time:

1. the hand-written part is taken out of the override, the App Manager's own blocks stay, and the original is kept
   beside it as `docker-compose.yml.hand-<stamp>`;
2. a running app is restarted and must stay up and answer (the check an app update gets, app_updates.verify);
3. an app that doesn't gets the original back and is restarted with it. That is remembered in
   ~/.wizard-os/hand-overrides-kept.json and tried again only when the app's version or the hand-written part
   changes, so an update never restarts an app for the same answer.

An app its owner stopped is not started for this: the change applies on its next start. A run cut off half way is
finished by the next one (`pending` in the same file).

Left alone: every override on an alongside box (the agent there has the box); the owner's own shell build
(my-release); on a Mac the three apps try-wizard's own setup writes unmarked lines for; a mount that shows the app the
owner's own files (hand_overrides.owner_mounts).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from . import hand_overrides as ho

KEPT_FILE = "hand-overrides-kept.json"
MAC_SETUP_APPS = {"hermes-agent", "wizard-agent-service", "wizard-voice-service"}
CRASHES = 2   # container restarts within the settle time that count as a crash loop


class NotNow(RuntimeError):
    """The app could not be restarted for a reason that says nothing about the override: try again next time."""


# ---------------------------------------------------------------- what is remembered

def _state(home) -> dict:
    try:
        st = json.loads((Path(home) / KEPT_FILE).read_text())
    except (OSError, ValueError):
        st = {}
    st = st if isinstance(st, dict) else {}
    return {k: st[k] if isinstance(st.get(k), dict) else {} for k in ("kept", "pending")}


def _save(home, st: dict) -> None:
    p = Path(home) / KEPT_FILE
    if not any(st.values()):
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, indent=2) + "\n")
    os.replace(tmp, p)


def _key(runtipi_root, store: str, app_id: str, part: dict) -> str:
    """The installed version of the app plus its hand-written part."""
    from .network import dump_yaml
    d = Path(runtipi_root) / "apps" / store / app_id
    h = hashlib.sha256(dump_yaml(part).encode())
    for name in (".wizard-commit", "config.json"):
        try:
            h.update((d / name).read_bytes())
        except OSError:
            pass
    return h.hexdigest()


def left_alone(home) -> set[str] | None:
    """Apps whose override is never retired here; None: not on this box at all (alongside)."""
    from . import alongside, browser_boundary, standard
    if alongside.load(Path(home)):
        return None
    return standard.personal_apps(Path(home)) | (MAC_SETUP_APPS if browser_boundary.mac_guest() else set())


def what_happens(home, row: dict) -> str:
    """The `left` text of a reported override on this box."""
    alone = left_alone(home)
    if alone is None or row["app"] in alone:
        return ho.LEFT if alone is None else "kept: this box's own setup wrote it"
    kept = _state(home)["kept"].get(row["app"])
    if kept:
        return f"kept: without it {kept.get('why')}; tried again when the app or this file changes"
    if row.get("owner_files") and not row["serious"]:
        return f"{ho.LEFT_FILES} ({'; '.join(row['owner_files'])[:200]})"
    if row["serious"] is None:
        return "kept: it can't be read"
    return ho.LEFT_STANDARD


# ---------------------------------------------------------------- one app

def _was(rt, urn: str) -> str:
    """running | broken (meant to run, but a container keeps crashing) | stopped | the state it is passing through."""
    from . import app_updates
    status = ho._status(rt, urn)
    if status not in ("running", "stopped"):
        return status or "not readable"
    states = app_updates._containers(urn)
    if "restarting" in states or (status == "stopped" and "running" in states):
        return "broken"
    return status


def _restart(c, rt, store: str, app_id: str) -> str | None:
    """Restart (or start) the app on what its files say now. None when Runtipi reports it running, else why not."""
    from . import cli, hermes_promotion
    urn = f"{app_id}:{store}"
    if app_id == ho.AGENT_APP:
        hermes_promotion.wait_for_work(c, "hand-overrides")   # its restart would cut off a running task
    try:
        res = cli.app_lifecycle(c, "restart" if ho._status(rt, urn) == "running" else "start", urn)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - Runtipi busy or not answering
        raise NotNow(f"it could not be restarted ({str(e)[:160] or type(e).__name__})") from None
    if res.get("graceful") == "called_off":
        raise NotNow(res["error"])
    return f"it does not start ({res['error']})" if res.get("error") else None


def _container_trouble(urn: str) -> str | None:
    """What a container list alone hides: one that lives a few seconds is often seen `running` (its restart count
    tells), and one that failed for good stays `exited` beside the others. A one-shot job that ended well is fine."""
    from .agent_link import _docker
    run = {"capture_output": True, "text": True, "timeout": 30, "check": False}
    try:
        ids = subprocess.run([*_docker(), "ps", "-aq", "--filter", f"label=runtipi.appurn={urn}"], **run).stdout.split()
        rows = subprocess.run([*_docker(), "inspect", "-f", "{{.RestartCount}} {{.State.Status}} {{.State.ExitCode}}",
                               *ids], **run).stdout.splitlines() if ids else []
    except (OSError, subprocess.SubprocessError):
        return None
    for restarts, state, code in (r.split() for r in rows if len(r.split()) == 3):
        if int(restarts) >= CRASHES:
            return "a container keeps restarting"
        if state in ("exited", "dead") and code != "0":
            return f"a container stopped with an error (exit code {code})"
    return None


def _unhealthy(c, rt, store: str, app_id: str, answered: bool | None) -> str | None:
    """Why the restarted app doesn't work, None when it does: the check an app update gets, on the same version."""
    from . import app_updates
    urn = f"{app_id}:{store}"
    why = app_updates.verify(c, rt, urn, app_id, {"status": "running", "version": 0},
                             {"status": "running", "to": 0, "running": 1, "endpoint_ok": answered})
    why = why or _container_trouble(urn)
    if not why and (status := ho._status(rt, urn)) != "running":
        why = f"it is {status or 'not readable'}"
    return why


def _finish(c, rt, store: str, app_id: str, job: dict, st: dict) -> dict:
    """The override is changed: put the app on it, check it, and put the original back when it doesn't work."""
    path, aside = ho.override_path(c.runtipi_root, store, app_id), Path(job["aside"])
    out = {"app": app_id, "file": str(path), "original": str(aside)}
    why = None
    remember = True
    if job["was"] in ("running", "broken"):
        try:
            why = _restart(c, rt, store, app_id)
            if not why:
                why = _unhealthy(c, rt, store, app_id, job.get("answered"))
        except NotNow as e:
            why, remember = str(e), False
    if why and (job["was"] == "running" or not remember):
        ho._move(aside, path)
        out = {"app": app_id, "file": str(path), "kept": why, "put_back": True}
        if remember:
            st["kept"][app_id] = {"why": why, "key": job["key"], "at": ho._stamp()}
        if remember or (job["was"] == "running" and ho._status(rt, f"{app_id}:{store}") != "running"):
            try:
                again = _restart(c, rt, store, app_id)
            except NotNow as e:
                again = str(e)
            if again:
                out["error"] = f"after the original was put back: {again}"
    else:
        st["kept"].pop(app_id, None)
        out["retired"] = True
        out["app_is"] = {"running": "running its released version", "stopped": "stopped; applies on its next start",
                         "not installed": "not installed"}.get(job["was"], "restarted on its released version")
        if why:   # it did not work with the override either
            out["error"] = f"it did not work before this either: {why}"
    st["pending"].pop(app_id, None)
    _save(c.home, st)
    return out


def _retire_app(c, rt, store: str, row: dict, installed: set[str], st: dict, stamp: str, dry_run: bool) -> dict | None:
    from . import app_updates
    app_id = row["app"]
    path = ho.override_path(c.runtipi_root, store, app_id)
    split = ho.without_hand_part(path, c.runtipi_root, store, app_id)
    if split is None:
        return None   # only the owner's own files, or not readable: `report` says so
    doc, part = split
    key = _key(c.runtipi_root, store, app_id, part)
    if st["kept"].get(app_id, {}).get("key") == key:
        return None   # tried on this very version: `report` says why it stays
    if dry_run:
        return {**row, "would": "put the app back on its released version, and undo that if it doesn't run",
                "left": ho.LEFT_STANDARD}
    urn = f"{app_id}:{store}"
    was = _was(rt, urn) if app_id in installed else "not installed"
    if was not in ("running", "broken", "stopped", "not installed"):
        return {"app": app_id, "skipped": f"the app is {was}; tried again on the next update"}
    job = {"aside": str(ho._aside_name(path, stamp)), "was": was, "key": key,
           "answered": app_updates.baseline(c, rt, app_id, was)}
    st["pending"][app_id] = job
    _save(c.home, st)
    ho._rewrite(path, doc, stamp)
    return {**_finish(c, rt, store, app_id, job, st), "reasons": row["reasons"]}


# ---------------------------------------------------------------- the step

def retire(c, rt, store: str, skip: set[str] | frozenset = frozenset(), *, dry_run: bool = False) -> list[dict]:
    """Retire every hand-written override hand_overrides.retire doesn't know. Never raises: each app reports alone."""
    alone = left_alone(c.home)
    if alone is None:
        return []
    skip = set(skip) | alone
    st, stamp, out = _state(c.home), ho._stamp(), []
    try:
        installed = ho.installed_ids(rt, store)
    except Exception as e:  # noqa: BLE001 - which apps run is not known: nothing is changed
        print(f"WARNING: hand-written overrides left for the next update: installed apps not readable ({str(e)[:120]})",
              file=sys.stderr)
        return []

    def step(app_id: str, run) -> None:
        try:
            res = run()
        except Exception as e:  # noqa: BLE001
            res = {"app": app_id, "error": f"{type(e).__name__}: {e}"[:300]}
        if res:
            out.append(res)
            if not dry_run:
                print(f"note: hand-written override of {app_id}: "
                      + (f"retired, {res['app_is']}" if res.get("retired") else
                         f"kept, without it {res['kept']}" if res.get("kept") else
                         str(res.get("skipped") or res.get("error"))), file=sys.stderr)

    if not dry_run:
        for app_id, job in list(st["pending"].items()):   # an earlier run was cut off
            if app_id not in installed or not Path(str(job.get("aside"))).is_file():
                st["pending"].pop(app_id)
                _save(c.home, st)
                continue
            step(app_id, lambda a=app_id, j=job: _finish(c, rt, store, a, j, st))
    for row in ho.report(c.runtipi_root, store, skip | {r["app"] for r in out}):
        step(row["app"], lambda r=row: _retire_app(c, rt, store, r, installed, st, stamp, dry_run))
    if out and not dry_run:
        ho._record(Path(c.home), stamp, out)
    return out
