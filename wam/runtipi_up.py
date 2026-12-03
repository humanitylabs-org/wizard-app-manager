"""The App Manager container itself (`runtipi`, the box's app installer) comes back when it is down (WAM#1165).

After a reboot on a slow box `runtipi` lost the race with its queue (RabbitMQ), exited, and Docker's own restart then
failed every time with `failed to create task for container: AlreadyExists: task <id>: already exists` (a stale
containerd task left by the exited container). Nothing noticed, and for three hours every install, start and stop
failed. The image now waits for the queue (packages/backend queue.factory.ts); this module is the backstop:

- `state()` reads the container (docker inspect); `doctor_row()` names it in `wam doctor`;
- `start()` (`wam runtipi-start`, `wam doctor --fix`, the Troubleshooter's one tap) starts the database and queue
  when they are stopped, then `runtipi`. When Docker refuses with the stale-task error, the container is removed and
  created again from the box's own compose files (a new container id has no stale task); its data lives in
  bind mounts and volumes, so nothing is lost. The installer recreates it the same way on every update;
- `start_watch()` (`wam serve`) starts it by itself when it crashed (exit code not 0, or Docker could not start
  it) and stayed down for a minute. A container someone stopped (exit code 0) is left stopped, and nothing is done
  while a WizardOS install or update runs (it stops and recreates `runtipi` itself). A container Docker keeps
  restarting (a crash loop) is left to Docker: `wam doctor` names it, since a start can't stop it crashing.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

NAME = "runtipi"
BASE = ("runtipi-db", "runtipi-queue")   # started first: the App Manager needs both
# Docker's two answers when the stopped container's old task state is still there: a live stale shim (Jan's box) or
# a task folder nobody removed (`mkdir .../io.containerd.runtime.v2.task/moby/<id>: file exists`).
STALE_TASK = ("alreadyexists", "already exists", "file exists")
DOWN_FOR_S = 60          # Docker's own restart policy gets the first minute
RETRY_AFTER_S = 300      # the watch tries again at most every 5 minutes
START_WAIT_S = 60        # how long start() waits for the container to report running


def _docker() -> list[str]:
    from .agent_link import _docker as d
    return d()


def _run(args: list[str], timeout: int = 60, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(_docker() + args, capture_output=True, text=True, timeout=timeout, cwd=cwd)


def _inspect(name: str) -> dict | None:
    """docker inspect's State of one container; None when it doesn't exist or Docker can't be asked."""
    try:
        p = _run(["inspect", "--format", "{{json .State}}", name], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode:
        return None
    try:
        return json.loads(p.stdout.strip() or "null")
    except ValueError:
        return None


def _ago(stamp: str | None, now: float | None = None) -> float | None:
    """Seconds since a Docker timestamp (FinishedAt), None when unset (0001-01-01) or unreadable."""
    if not stamp or stamp.startswith("0001-"):
        return None
    try:
        s = stamp.rstrip("Z")
        if "." in s:
            head, frac = s.split(".", 1)
            s = f"{head}.{frac[:6]}"
        t = datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    return (time.time() if now is None else now) - t


def state() -> dict | None:
    """{status, running, exit_code, error, down_s} for `runtipi`, or None when there is no such container."""
    st = _inspect(NAME)
    if st is None:
        return None
    # `restarting` is Docker's restart policy between two crashes: not serving, and not something a start can fix.
    restarting = bool(st.get("Restarting")) or st.get("Status") == "restarting"
    running = bool(st.get("Running")) and not restarting
    return {"status": "restarting" if restarting else st.get("Status") or "", "running": running,
            "restarting": restarting, "exit_code": st.get("ExitCode"), "error": (st.get("Error") or "").strip(),
            "down_s": None if running else _ago(st.get("FinishedAt"))}


def crashed(s: dict | None) -> bool:
    """Down by itself (exit code not 0, or Docker could not start it), not stopped by a person (exit code 0)."""
    return bool(s) and not s["running"] and s["status"] in ("exited", "dead", "created") and (
        bool(s["error"]) or s["exit_code"] not in (0, None))


def _stale_task(text: str) -> bool:
    t = (text or "").lower()
    return "create task" in t and any(w in t for w in STALE_TASK)


def _compose(root: Path) -> list[str]:
    files = ["-f", "docker-compose.yml"]
    if (root / "user-config" / "tipi-compose.yml").is_file():
        files += ["-f", "user-config/tipi-compose.yml"]
    return ["compose", "-p", "runtipi", *files]


@contextlib.contextmanager
def _lock(home: Path):
    """One start at a time (the watch, the Troubleshooter and `wam doctor --fix` may all try)."""
    import fcntl
    home.mkdir(parents=True, exist_ok=True)
    with open(home / "runtipi-start.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _wait_running(wait_s: float) -> dict | None:
    deadline = time.monotonic() + wait_s
    s = state()
    while not (s and s["running"]) and time.monotonic() < deadline:
        time.sleep(2)
        s = state()
    return s


def start(home: Path, root: Path, wait_s: float = START_WAIT_S) -> dict:
    """Make `runtipi` run. {ok, action, detail}: action is none (it already ran), start, recreate or failed."""
    with _lock(home):
        s = state()
        if s is None:
            return {"ok": False, "action": "failed",
                    "detail": "there is no runtipi container (rerun the WizardOS installer to create it)"}
        if s["running"]:
            return {"ok": True, "action": "none", "detail": f"runtipi is {s['status']}"}
        if s.get("restarting"):
            return {"ok": False, "action": "failed", "detail": "Docker keeps restarting runtipi (it crashes again, exit "
                    f"code {s['exit_code']}); starting it can't help: `docker logs runtipi` says why"}
        for name in BASE:   # the App Manager waits for both; start them when they are stopped too
            b = _inspect(name)
            if b and not b.get("Running"):
                _run(["start", name], timeout=120)
        p = _run(["start", NAME], timeout=120)
        out = (p.stderr or p.stdout).strip()
        action = "start"
        if p.returncode:
            if not _stale_task(out):
                return {"ok": False, "action": "failed", "detail": f"docker start runtipi: {out[-300:]}"}
            # The exited container's task is still held by Docker's runtime: a new container (new id) has none.
            action = "recreate"
            if not (root / "docker-compose.yml").is_file():
                return {"ok": False, "action": "failed",
                        "detail": f"Docker kept an old runtipi task and {root}/docker-compose.yml is missing, so it "
                                  "can't be created again; restarting Docker clears it"}
            rm = _run(["rm", "-f", NAME], timeout=120)
            if rm.returncode:
                return {"ok": False, "action": "failed",
                        "detail": "Docker kept an old runtipi task and won't remove the container "
                                  f"({(rm.stderr or rm.stdout).strip()[-200:]}); restarting Docker clears it"}
            up = _run([*_compose(root), "up", "-d", "--no-deps", NAME], timeout=600, cwd=root)
            if up.returncode:
                return {"ok": False, "action": "failed",
                        "detail": f"compose up runtipi: {(up.stderr or up.stdout).strip()[-300:]}"}
        s = _wait_running(wait_s)
        if s and s["running"]:
            how = "created again (Docker held an old task of the stopped one)" if action == "recreate" else "started"
            return {"ok": True, "action": action, "detail": f"runtipi {how}"}
        return {"ok": False, "action": "failed",
                "detail": f"runtipi did not stay running ({(s or {}).get('status') or 'missing'}"
                          f"{', ' + s['error'][:160] if s and s['error'] else ''}); `docker logs runtipi` says why"}


def doctor_row() -> tuple[str, bool, str] | None:
    """`wam doctor`: the App Manager container runs. None when Docker can't be asked or there is no such container
    (not a Runtipi box), so the other rows decide."""
    s = state()
    if s is None:
        return None
    if s["running"]:
        return ("App installer (runtipi) is running", True, s["status"])
    if s.get("restarting"):
        return ("App installer (runtipi) is running", False,
                f"it keeps crashing and Docker keeps restarting it (exit code {s['exit_code']}): every app install, "
                "start and stop fails; `docker logs runtipi` says why")
    why = f"exit code {s['exit_code']}" + (f", {s['error'][:160]}" if s["error"] else "")
    return ("App installer (runtipi) is running", False,
            f"{s['status']} ({why}): every app install, start and stop fails; `wam runtipi-start` starts it")


def _updating(home: Path) -> bool:
    try:
        from . import updates
        return updates.install_state(home) in updates.ACTIVE
    except Exception:  # noqa: BLE001 - unreadable state: don't act
        return True


def watch_once(home: Path, root: Path, last: dict, now: float | None = None, log=print) -> dict | None:
    """One watch step: start `runtipi` when it crashed and stayed down DOWN_FOR_S. Returns start()'s result or None."""
    now = time.monotonic() if now is None else now
    s = state()
    if s is None or not crashed(s) or (s["down_s"] is not None and s["down_s"] < DOWN_FOR_S):
        return None
    if last.get("at") is not None and now - last["at"] < RETRY_AFTER_S:
        return None
    if _updating(home):
        return None
    last["at"] = now
    log(f"runtipi is {s['status']} (exit code {s['exit_code']}{', ' + s['error'][:160] if s['error'] else ''}): "
        "starting it", flush=True)
    r = start(home, root)
    log(f"runtipi: {r['detail']}", flush=True)
    return r


def start_watch(c, every: float = 60.0) -> None:
    """`wam serve`: check `runtipi` every minute and start it when it went down by itself."""
    last: dict = {}

    def loop():
        while True:
            try:
                watch_once(c.home, c.runtipi_root, last)
            except Exception:  # noqa: BLE001 - never takes the API down
                pass
            time.sleep(every)
    threading.Thread(target=loop, name="runtipi-watch", daemon=True).start()
