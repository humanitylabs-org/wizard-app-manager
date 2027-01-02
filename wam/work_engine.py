"""The agent's running work when this account can't read its data folder (wizard-app-manager#2034).

The `hermes-agent` app's data belongs to the user inside its container. With rootless Docker that is another uid on the
host, with separate accounts another account; the folder is 0700 and stays so. So the same readers (work.py) run
inside that container, as the folder's owner there, and only their answer comes out.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

APP = "hermes-agent"
HOME = "/opt/data"      # the agent's data folder inside its container
TIMEOUT = 30

# Root in the container steps down to the folder's owner first: SQLite may create a database's -shm file while
# reading, and one owned by root would lock the agent out.
_BOOT = """import json, os, pathlib, sys
home = pathlib.Path(sys.argv[1])
owner = os.stat(home / "state.db" if (home / "state.db").exists() else home)
if os.geteuid() == 0 and owner.st_uid:
    os.setgroups([])
    os.setgid(owner.st_gid)
    os.setuid(owner.st_uid)
readers = {"__name__": "wizard_work"}
exec(compile(sys.stdin.read(), "work.py", "exec"), readers)
print(json.dumps(readers["report"](home, float(sys.argv[2]))))
"""


class Unreadable(Exception):
    """Nobody could say what the agent is doing (never the same as idle)."""


class NotRunning(Unreadable):
    """The agent's container is there but restarting or paused."""


_cache: dict[str, tuple[float, dict | None]] = {}


def is_engine_home(hh: Path) -> bool:
    """Whether `hh` is the data folder of a Runtipi `hermes-agent` app (…/app-data/<store>/hermes-agent/data)."""
    return hh.parts[-2:] == (APP, "data") and hh.parts[-4:-3] == ("app-data",)


def _engine(docker: list[str], urn: str) -> str | None:
    """The id of the running container that has the agent's data at HOME; None when Docker shows it isn't running.
    Runtipi removes a stopped app's containers, so "none" counts only from the Docker that runs Runtipi itself (a
    rootless box can have a second, empty one)."""
    from . import network
    ids = network._run(docker, "ps", "-aq", "--filter", f"label=runtipi.appurn={urn}").stdout.split()
    found = network._inspect_present(docker, ["inspect"], ids) if ids else []
    if not found:
        if network._run(docker, "inspect", "--type", "container", "runtipi", check=False).returncode:
            raise Unreadable("this Docker doesn't run the box's apps")
        return None
    engines = [c for c in found if any(m.get("Destination") == HOME for m in c.get("Mounts") or [])]
    if not engines:
        raise Unreadable("the agent's container wasn't found")
    states = {(c.get("State") or {}).get("Status"): c["Id"] for c in engines}
    if "running" in states:
        return states["running"]
    odd = sorted(str(s) for s in set(states) - {"created", "exited", "dead", "removing"})
    if odd:
        raise NotRunning(f"the agent's container is {odd[0]}")
    return None


def _report(out: str) -> dict:
    try:
        doc = json.loads(out.strip().splitlines()[-1])
        items = doc["items"]
        if not all(isinstance(i["kind"], str) and isinstance(i["name"], str) and isinstance(i["stops_at"], str)
                   for i in items):
            raise ValueError("unexpected items")
        return {"items": items, "wrote": doc["wrote"], "gateway": doc["gateway"]}
    except (IndexError, KeyError, TypeError, ValueError) as e:
        raise Unreadable("the agent's container gave no usable answer") from e


def _read(hh: Path, now: float) -> dict | None:
    from . import network, work
    from .backup.box import HermesRunner
    if not is_engine_home(hh):
        raise Unreadable(f"this account may not read {hh}")     # a host Hermes of another account: no container
    try:
        docker = network.docker_cmd()
        engine = _engine(docker, f"{APP}:{hh.parents[1].name}")
        if engine is None:
            return None
        p = subprocess.run([*docker, "exec", "-i", engine, HermesRunner.IMAGE_PYTHON, "-I", "-c", _BOOT, HOME,
                            str(now)], input=Path(work.__file__).read_text(encoding="utf-8"),
                           capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError, network.NetworkError) as e:
        raise Unreadable(f"Docker didn't answer: {e}") from e
    if p.returncode:
        raise Unreadable(((p.stderr or p.stdout).strip().splitlines() or ["the agent's container refused"])[-1])
    return _report(p.stdout)


def read(hh: Path, now: float, max_age: float = 10) -> dict | None:
    """work.report() of the agent app's data folder `hh`, read inside its container (an answer is reused for
    `max_age` seconds); None when the container isn't running, so nothing in it is. Raises Unreadable."""
    hit = _cache.get(str(hh))
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    rep = _read(hh, now)
    _cache[str(hh)] = (time.monotonic(), rep)
    return rep
