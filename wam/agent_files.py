"""The agent app's config, skills and builds when its data folder isn't this account's (wizard-app-manager#2058, #2071).

The `hermes-agent` app's data belongs to the user inside its container: another uid on the host with rootless Docker,
another account with separate accounts. Hermes closes the folder (0700) each time it saves a sign-in, so no mode or
access entry on it lasts. The steps that need it (ACTIONS) therefore run inside the agent's
container as the folder's owner, and only their answer comes out. This account's own folder is used directly.
"""
from __future__ import annotations

import functools
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

from . import agent_builds

TIMEOUT = 300     # a stopped agent's image may have to be downloaded again

# What the actions need of wam, sent along: the container has no copy of this version yet.
_SENT = ("__init__.py", "agent_files.py", "builder_bundle.py", "builder_legacy.json", "builder_local_copy.json",
         "agent_builds.py", "build_source.py", "_vendor")

# Root in the container steps down to the owner first, so what it writes stays the agent's own.
_BOOT = """import json, os, pwd, sys, tarfile, tempfile
home, config = sys.argv[1], os.path.join(sys.argv[1], "config.yaml")
owner = os.stat(config if os.path.exists(config) else home)
if os.geteuid() == 0 and owner.st_uid:
    os.setgroups([])
    os.setgid(owner.st_gid)
    os.setuid(owner.st_uid)
try:
    os.environ["HOME"] = pwd.getpwuid(os.geteuid()).pw_dir
except KeyError:
    os.environ["HOME"] = home
sys.dont_write_bytecode = True
with tempfile.TemporaryDirectory() as code:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as sent:
        sent.extractall(code, filter="data")
    sys.path.insert(0, code)
    from wam import agent_files
    print(json.dumps(agent_files.answer(home, sys.argv[2], json.loads(sys.argv[3]))))
"""


class Unreachable(Exception):
    """The agent's container can't be used right now."""


# --- what is done in the folder, as whoever owns it -------------------------------------------------------------

def _register(home: Path, os_home: str, runtime: str) -> dict:
    from . import builder_bundle as bb
    config = home / "config.yaml"
    before = bb._read_bytes(config) if config.exists() else None
    bb.register(home, os_home, runtime)
    return {"changed": bb._read_bytes(config) != before}


def _discovery(home: Path, os_home: str, runtime: str | None) -> dict:
    from . import builder_bundle as bb
    ok, detail = bb.discovery(home, os_home, runtime)
    return {"ok": ok, "detail": detail}


def _terminal(home: Path) -> dict:
    """Where the agent's terminal commands run; nothing else of its config leaves the folder."""
    import yaml
    from . import builder_bundle as bb
    terminal = (yaml.safe_load(bb._read_text(home / "config.yaml")) or {}).get("terminal") or {}
    return {k: terminal[k] for k in ("backend", "ssh_host", "ssh_user", "ssh_port", "ssh_key") if k in terminal}


def _make_dirs(home: Path, names: list[str]) -> dict:
    made = []
    for name in names:
        try:
            (home / name).mkdir(parents=True, exist_ok=True)
            made.append(name)
        except OSError:
            pass
    return {"made": made}


ACTIONS = {"register": _register, "discovery": _discovery, "terminal": _terminal, "make_dirs": _make_dirs,
           "find_build": agent_builds.look, "read_build": agent_builds.read_source,
           "write_marker": agent_builds.write_marker}


def answer(home: str, action: str, args: dict) -> dict:
    """In the container: {"result": ...} or {"error": why}."""
    import yaml
    try:
        return {"result": ACTIONS[action](Path(home), **args)}
    except (OSError, ValueError, yaml.YAMLError) as e:
        return {"error": str(e)}


# --- choosing where it runs -------------------------------------------------------------------------------------

def foreign(home: Path) -> bool:
    """Whether `home` is the agent app's data folder and another account's (or closed to this one)."""
    from .work_engine import is_engine_home
    if not is_engine_home(home):
        return False
    try:
        if os.stat(home).st_uid != os.geteuid() or not os.access(home, os.R_OK | os.X_OK):
            return True
        return os.stat(home / "config.yaml").st_uid != os.geteuid()
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


def running(home: Path) -> bool:
    """Whether the agent's container runs, so `do` needs no one-off container."""
    from . import network, work_engine
    try:
        return bool(work_engine._engine(network.docker_cmd(), _urn(home)))
    except (OSError, ValueError, subprocess.SubprocessError, network.NetworkError, work_engine.Unreadable):
        return False


def _urn(home: Path) -> str:
    from . import work_engine
    return f"{work_engine.APP}:{home.parents[1].name}"


@functools.cache
def _code() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name in _SENT:
            tar.add(Path(__file__).with_name(name), f"wam/{name}",
                    filter=lambda m: None if "__pycache__" in m.name else m)
    return out.getvalue()


def _commands(home: Path, args: list[str]):
    """The ways into the folder: the running agent's container, else (stopped, restarting) a one-off container of
    the agent's own image with the folder mounted, as its owner."""
    from . import network, work_engine
    from .backup.box import MAIN_AGENT, Agent, Box, HermesRunner
    urn = _urn(home)
    docker = network.docker_cmd()
    try:
        engine = work_engine._engine(docker, urn)
    except work_engine.NotRunning:
        engine = None
    if engine:
        yield [*docker, "exec", "-i", engine, HermesRunner.IMAGE_PYTHON, *args]
    runner = HermesRunner(Box(runtipi_root=home.parents[3]))
    yield runner._docker_argv(Agent(MAIN_AGENT, True, home, "container", urn), HermesRunner.IMAGE_PYTHON, args, [])


def _inside(home: Path, action: str, args: dict) -> dict:
    from . import network, work_engine
    from .backup.box import HermesError
    why = ""
    try:
        for cmd in _commands(home, ["-I", "-c", _BOOT, work_engine.HOME, action, json.dumps(args)]):
            p = subprocess.run(cmd, input=_code(), capture_output=True, timeout=TIMEOUT)
            lines = p.stdout.decode(errors="replace").strip().splitlines()
            if p.returncode == 0 and lines:
                doc = json.loads(lines[-1])
                break
            why = (p.stderr.decode(errors="replace").strip().splitlines() or ["no answer"])[-1]
        else:
            raise Unreachable(why)
    except (OSError, ValueError, subprocess.SubprocessError, network.NetworkError, HermesError,
            work_engine.Unreadable) as e:
        raise Unreachable(str(e)) from e
    if "error" in doc:
        raise ValueError(doc["error"])
    return doc["result"]


def do(home: Path, action: str, **args) -> dict:
    """Run one of ACTIONS on the agent's folder `home`. Without a usable container it is tried from here, which a
    folder this account may enter (and passwordless sudo for a file in it) still allows. Raises OSError, ValueError."""
    home = Path(home)
    if not foreign(home):
        return ACTIONS[action](home, **args)
    try:
        return _inside(home, action, args)
    except Unreachable as e:
        try:
            return ACTIONS[action](home, **args)
        except PermissionError as denied:
            raise PermissionError(f"{denied}; the agent's container could not be used either: {e}") from e
