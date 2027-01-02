"""The agent runtime helper on every fresh box (wizard-agent-service#582, DECISIONS #115).

The Agent Service creates agents (the private agent that private first makes when Tinfoil connects, any agent the
owner adds) through a small host helper, `ops/agent-runtime/agent_runtime.py` in wizard-agent-service: the only
piece that touches Docker and Runtipi for agents, because the Service never gets the Docker socket. Until now only
hand-provisioned boxes had it, so on a standard install every agent creation failed with `runtime_unavailable`.

`wam agent-runtime` (run by install.sh on every fresh install and rerun, so `wam updates --apply` brings it too):
- fetches the Agent Service commit the release pins (`components.wizard-agent-service`), or its main on an unpinned
  box, proves the checkout is exactly that commit, and copies `ops/agent-runtime` to
  ~/.local/share/wizard-agent-runtime/releases/<commit> (`current` points at it; the running helper never sees a
  half-copied tree);
- makes the helper's bearer token once (~/.wizard-os/agent-runtime/token);
- writes the systemd user unit `wizard-agent-runtime.service`: the runtipi driver with this App Manager checkout,
  the Agent Service's own agents folder, and a Unix socket (~/.wizard-os/agent-runtime/sock/runtime.sock) instead of
  a TCP port. The fresh-mode Agent Service sits in Runtipi's network and can't reach the host's loopback; a socket
  folder mounted into that one container is the narrowest way in, and nothing new listens on any network;
- writes its own marked block (`x-wizard-agent-runtime`) into the Agent Service's Runtipi user-config override:
  WIZARD_AGENT_RUNTIME_URL=unix:..., the token file (read-only), WIZARD_AGENT_UPSTREAM=network (agents are reached
  by their app name on the same network), and restarts the Agent Service when that block changed;
- when the main agent runs in its own container (the hermes-agent app), mounts that agent's output folders
  read-only at the paths the agent reports them (/opt/data/cache/...) and lists them in WIZARD_AGENT_ARTIFACT_ROOTS,
  so pictures and files the agent sends with MEDIA:/opt/data/... show in chat instead of "[file: x unavailable]";
- under rootless Docker, starts the helper inside the Docker daemon's own user namespace (#1852): the containers'
  users are the owner's subordinate uids there (uid 1000 in the Agent Service is host uid 100999), so the owner
  can't read their private folders from outside it. Inside it the owner is root over exactly those uids, a right
  the owner already has through Docker, and every uid reads as the containers see it;
- leaves alone a hand-installed helper (a unit this command did not write) and alongside boxes, whose Agent Service
  runs on the host network and keeps whatever its owner set up. Only the switch from alongside to standard sets such a
  helper aside, and only when the switched Agent Service no longer names it (#1917).

WIZARD_AGENT_RUNTIME=0 skips it. Status lands in ~/.wizard-os/agent-runtime.json.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import socket
import time
import subprocess
import sys
from pathlib import Path

from . import browser_boundary as _bb

REPO = "humanitylabs-org/wizard-agent-service"
UNIT = "wizard-agent-runtime.service"
MARK = "x-wizard-agent-runtime"
MARKER = "# Written by `wam agent-runtime` (wizard-app-manager); rerun the installer to update."
ROLES = ("service", "bundle")   # the apps that run an Agent Service (alongside.role_of)
SOCKET_MOUNT = "/run/wizard-agent-runtime"
TOKEN_MOUNT = "/run/wizard-agent-runtime-token"
KEEP_RELEASES = 3
UNIT_PATH = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")   # systemd's own default
_SAFE = re.compile(r"^/[A-Za-z0-9._/@+-]+$")
AGENT_APP = "hermes-agent"       # the main agent's app; its home folder is mounted at /opt/data in its container
AGENT_HOME_MOUNT = "/opt/data"
ARTIFACT_ROOTS = "WIZARD_AGENT_ARTIFACT_ROOTS"
RECIPE_ROOTS = ("/hermes/cache/images", "/media")   # the Agent Service recipe's own roots, always kept
_HEX = re.compile(r"[0-9a-f]{64}")


def _run(args, timeout=120, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, **kw)


def paths(home: Path | None = None, wizard_home: Path | None = None) -> dict:
    h = Path(home or Path.home())
    w = Path(wizard_home or h / ".wizard-os")
    share = h / ".local/share/wizard-agent-runtime"
    own = w / "agent-runtime"
    return {"share": share, "src": share / "src", "releases": share / "releases", "current": share / "current",
            "units": h / ".config/systemd/user", "own": own, "token": own / "token", "sock_dir": own / "sock",
            "socket": own / "sock" / "runtime.sock", "status": w / "agent-runtime.json"}


def pinned_source() -> tuple[str, str, bool]:
    """(repo, ref, pinned). A release pins the Agent Service's full commit; an unpinned box follows main."""
    from . import release_pins
    rel = release_pins.load() or {}
    row = (rel.get("components") or {}).get("wizard-agent-service") or {}
    repo, commit = str(row.get("repo") or REPO), str(row.get("commit") or "")
    if row:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repo) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("release components.wizard-agent-service needs owner/repo and a full commit")
        return repo, commit, True
    return REPO, "main", False


def fetch(repo: str, ref: str, dest: Path) -> str:
    """Exactly `ref` of a public repo in dest (detached, clean, only ops/agent-runtime checked out). Returns the commit."""
    url = os.environ.get("WAM_AGENT_RUNTIME_REPO_URL") or f"https://github.com/{repo}.git"
    if not (dest / ".git").is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        if _run(["git", "init", "-q", str(dest)]).returncode:
            raise ValueError("git init failed")
    g = ["git", "-C", str(dest)]
    _run([*g, "remote", "remove", "origin"])
    _run([*g, "remote", "add", "origin", url])
    _run([*g, "sparse-checkout", "set", "--no-cone", "/ops/agent-runtime/"])
    if (p := _run([*g, "fetch", "-q", "--depth", "1", "origin", ref], 300)).returncode:
        raise ValueError(f"could not fetch {repo} {ref[:12]}: {(p.stderr or p.stdout).strip()[-200:]}")
    if (p := _run([*g, "checkout", "-q", "--force", "--detach", "FETCH_HEAD"])).returncode:
        raise ValueError(f"checkout failed: {p.stderr.strip()[-200:]}")
    _run([*g, "clean", "-qfdx"])
    head = _run([*g, "rev-parse", "HEAD"]).stdout.strip()
    if re.fullmatch(r"[0-9a-f]{40}", ref) and head != ref:
        raise ValueError(f"checkout is {head[:12]}, not the pinned {ref[:12]}")
    if _run([*g, "status", "--porcelain", "--untracked-files=no"]).stdout.strip():
        raise ValueError("checkout is not clean")
    if not (dest / "ops/agent-runtime/agent_runtime.py").is_file():
        raise ValueError("fetched tree has no ops/agent-runtime/agent_runtime.py")
    return head


def supports_socket(tree: Path) -> bool:
    """An Agent Service release older than wizard-agent-service#593 has no --socket listener."""
    try:
        return '"--socket"' in (tree / "agent_runtime.py").read_text()
    except OSError:
        return False


def supports_tinfoil_volume(tree: Path) -> bool:
    """wizard-agent-service#595: the helper can read the key the owner saved in the Tinfoil app from its volume."""
    try:
        return 'add_argument("--tinfoil-key-volume"' in (tree / "agent_runtime.py").read_text()
    except OSError:
        return False


def supports_tinfoil_json(tree: Path) -> bool:
    """wizard-agent-service#596: --tinfoil-key-file may be the Tinfoil app's own connection.json (an older helper
    would take that JSON line for the key itself, so it is passed only when the helper can read it)."""
    try:
        return "the Tinfoil app's own connection.json" in (tree / "agent_runtime.py").read_text()
    except OSError:
        return False


def tinfoil_key_file(runtipi_root: Path, store: str) -> Path:
    """Where Runtipi keeps the Tinfoil app's data volume as app-data storage on a fresh box (wam#289): the key the
    owner pasted is in its private/connection.json. The helper reads only that key, on every apply."""
    return Path(runtipi_root) / "app-data" / store / "wizard-tinfoil" / "volumes" / "tinfoil-private-data" / "private" / "connection.json"


# The Tinfoil app's fixed data volume (wizard-tinfoil runtipi/docker-compose.yml); its private/connection.json holds
# the key the owner pasted. The helper reads only that key, on every apply, and puts it in the private agent's .env.
TINFOIL_VOLUME = "wizard-tinfoil-private-data"

UNIX_CLIENT = b"unixSocketFetch"   # wizard-agent-service#593: the Service's client for a unix: runtime URL


def service_reads_unix(store: str, app_id: str, docker: list[str] | None = None) -> bool | None:
    """Whether the Agent Service this app runs can use a `unix:` runtime URL. An older image throws at start on one
    ("agent runtime must be a loopback or box-network http address") and the Service never comes up, so the block
    must only be written for an image that has the client. Reads server/agents.mjs out of the app's container
    (`docker cp` works on a stopped or restarting one too). None when it can't be told (no container yet)."""
    if docker is None:
        from .network import docker_cmd
        docker = docker_cmd()
    name = f"{app_id}_{store}-{app_id}-1"   # Runtipi's compose project naming
    try:
        p = subprocess.run([*docker, "cp", f"{name}:/app/server/agents.mjs", "-"], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode or not p.stdout:
        return None
    return UNIX_CLIENT in p.stdout


def foreign_writer(agents: Path) -> int | None:
    """The host uid the Agent Service writes its agent folders as, when that is not this user. The Service keeps
    each agent's folder 0700 and its files 0600, so a helper running as another uid can't read them (it answers
    agent_not_found). That happens on rootful Docker where the box owner is not uid 1000 (the Service image's user);
    under rootless Docker the helper runs in the daemon's user namespace instead (`userns_exec`). None when every
    file the Service wrote here is ours, or it wrote none yet."""
    me = os.getuid()
    try:
        for f in sorted(agents.iterdir()):
            if f.name.startswith(".") and f.is_file() and not f.is_symlink() and f.stat().st_uid != me:
                return f.stat().st_uid
    except OSError:
        return None
    return None


def userns_exec(pid: str) -> list[str]:
    """The command prefix that runs a program in the user namespace of process `pid` (only that namespace: files,
    network and processes stay the host's), as the owner, who is root in it."""
    return ["nsenter", "--user", "--preserve-credentials", "--target", pid, "--"]


def rootless_pid() -> str | None:
    """The owner's rootless Docker daemon, whose user namespace maps the containers' users; None when it isn't up."""
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    try:
        pid = Path(run, "docker.pid").read_text().strip()
    except OSError:
        return None
    return pid if pid.isdigit() and Path("/proc", pid).is_dir() else None


def stage_release(p: dict, commit: str) -> tuple[Path, bool]:
    """Copy ops/agent-runtime of the checkout into releases/<commit> once and point `current` at it atomically.
    (release dir, whether `current` moved)."""
    rel = p["releases"] / commit
    if not (rel / "agent_runtime.py").is_file():
        tmp = p["releases"] / f".{commit}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(p["src"] / "ops/agent-runtime", tmp, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.rmtree(rel, ignore_errors=True)
        tmp.rename(rel)
    try:
        moved = os.readlink(p["current"]) != str(rel)
    except OSError:
        moved = True
    if moved:
        link = p["share"] / ".current.tmp"
        link.unlink(missing_ok=True)
        link.symlink_to(rel)
        link.replace(p["current"])
    old = sorted((d for d in p["releases"].iterdir() if d.is_dir() and not d.name.startswith(".") and d != rel),
                 key=lambda d: d.stat().st_mtime, reverse=True)
    for d in old[KEEP_RELEASES - 1:]:
        shutil.rmtree(d, ignore_errors=True)
    return rel, moved


def ensure_token(p: dict) -> bool:
    """The helper's bearer token, made once (32 random bytes, hex). Its folder is 0700; the file is 0644 so the Agent
    Service's container user can read its own read-only mount of it, whatever host uid it maps to. True when it was
    (re)made: a new file is a new inode, so the running helper (token in memory) and the Agent Service (a bind mount
    of the old inode) both have to start again to see it. Also True when a good token was private to the owner (a
    hand-installed helper's, #1917): the Agent Service, another user in standard mode, could not read it at start."""
    t = p["token"]
    t.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(t.parent, 0o700)
    try:
        if _HEX.fullmatch(t.read_text().strip()):
            if t.stat().st_mode & 0o004:
                return False
            os.chmod(t, 0o644)
            return True
    except OSError:
        pass
    tmp = t.with_name(t.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32) + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(t)
    return True


def agents_dir(runtipi_root: Path, store: str, app_id: str) -> Path:
    """The fresh-mode Agent Service's own agents folder on the host (its /state/wizard-os/agents)."""
    return Path(runtipi_root) / "app-data" / store / app_id / "data" / "wizard-os" / "agents"


def docker_dir() -> str | None:
    """The folder of the docker CLI this install uses (cli.main puts a ~/bin one on PATH). None when a unit file can't
    carry it."""
    found = shutil.which("docker")
    folder = os.path.dirname(os.path.abspath(found)) if found else ""
    return folder if _SAFE.fullmatch(folder) else None


def unit_text(p: dict, python: str, wam_dir: Path, agents: Path, runtipi_root: Path, tinfoil_volume: str = "",
              tinfoil_file: Path | None = None, rootless: bool = False, docker_bin: str | None = None) -> str:
    for v in (python, str(wam_dir), str(agents), str(runtipi_root), str(p["token"]), str(p["socket"]), str(p["current"]),
              *([str(tinfoil_file)] if tinfoil_file else [])):
        if not _SAFE.fullmatch(v):
            raise ValueError(f"path {v!r} has characters a unit file can't carry safely")
    current, token, sock = p["current"], p["token"], p["socket"]
    start = (f"{python} {current}/agent_runtime.py --driver runtipi --wam {wam_dir} --agents-dir {agents} --token-file {token} "
             f"--socket {sock} --home-mount alongside{f' --tinfoil-key-file {tinfoil_file}' if tinfoil_file else ''}"
             f"{f' --tinfoil-key-volume {tinfoil_volume}' if tinfoil_volume else ''}")
    env = ""
    if rootless:
        # The daemon's pid is read at every start ($$ is systemd's escape for $). Docker not up yet at boot: this
        # exits non-zero and Restart= tries again.
        enter = " ".join(userns_exec('"$$(cat %t/docker.pid)"'))
        start = f"/bin/sh -c 'exec {enter} {start}'"
        env = "Environment=DOCKER_HOST=unix://%t/docker.sock\n"
    if docker_bin and docker_bin not in UNIT_PATH:   # it runs plain `docker`: the installer's, wherever it is (#1866)
        env += f"Environment=PATH={':'.join((docker_bin, *UNIT_PATH))}\n"
    return f"""{MARKER}
# The agent runtime helper (wizard-agent-service ops/agent-runtime): creates and runs agent containers for the
# Agent Service, which reaches it only through the Unix socket below (mounted into its container).
[Unit]
Description=WizardOS agent runtime helper (agent containers for the Agent Service)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
Environment=RUNTIPI_ROOT={runtipi_root}
Environment=PYTHONDONTWRITEBYTECODE=1
WorkingDirectory={current}
{env}ExecStart={start}
Restart=on-failure
RestartSec=3
UMask=0077
# No NoNewPrivileges, seccomp or path sandboxing: a user unit may reach Docker through setgid `sg docker`, which
# those options block (wizard-agent-service ops/host-container/README.md).

[Install]
WantedBy=default.target
"""


def hand_installed(p: dict) -> bool:
    f = p["units"] / UNIT
    try:
        return f.is_file() and MARKER not in f.read_text()
    except OSError:
        return True


def service_uses_helper(store: str, app_id: str, docker: list[str] | None = None) -> bool | None:
    """Whether the Agent Service's container names any helper (WIZARD_AGENT_RUNTIME_URL). None when it can't be told."""
    if docker is None:
        from .network import docker_cmd
        docker = docker_cmd()
    try:
        r = _run([*docker, "inspect", "-f", "{{json .Config.Env}}", f"{app_id}_{store}-{app_id}-1"], 60)
        env = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return any(re.match(r"WIZARD_AGENT_RUNTIME_URL=.", e) for e in env) if isinstance(env, list) else None


def set_aside(p: dict, sc) -> list[str]:
    """Stop a hand-installed helper and rename its unit (and drop-ins) to <name>.by-hand; nothing is deleted."""
    sc("disable", "--now", UNIT)
    moved = []
    for f in (p["units"] / UNIT, p["units"] / f"{UNIT}.d"):
        if not f.exists():
            continue
        to, n = f.with_name(f.name + ".by-hand"), 1
        while to.exists():
            n += 1
            to = f.with_name(f"{f.name}.by-hand{n}")
        f.rename(to)
        moved.append(str(to))
    return moved


def kept_reason(p: dict) -> str:
    """Why a hand-installed helper stays, and how its owner changes to WizardOS's own (#1915, #1917)."""
    unit = p["units"] / UNIT
    old = [unit, *(d for d in [unit.with_name(UNIT + ".d")] if d.is_dir())]   # a drop-in would override our unit too
    away = " && ".join(f"mv {shlex.quote(str(f))} {shlex.quote(str(f) + '.by-hand')}" for f in old)
    return (f"a hand-installed {UNIT} exists; left exactly as it is. WizardOS updates never change it, so newer tools "
            "(the USB phone) may not work through it. To use WizardOS's own helper instead, first check no agent still "
            f"needs the old one (its agents are not moved over), then: systemctl --user disable --now {UNIT} && {away} "
            "&& wam agent-runtime")


def agent_home(runtipi_root: Path, store: str) -> Path:
    """The containerised main agent's home on the host (its /opt/data), where it writes the files it sends."""
    return Path(runtipi_root) / "app-data" / store / AGENT_APP / "data"


# Makes each missing output folder as the home's owner and prints the ones that are there. It becomes that user first,
# so a link the agent planted in its home leads nowhere the agent couldn't write itself.
_MAKE_OUTPUTS = """
import os, sys
home = sys.argv[1]
os.chdir(home)   # before the switch: the agent's user can't walk through the owner's own home folder
st = os.stat(".")
os.setgroups([]); os.setgid(st.st_gid); os.setuid(st.st_uid)
for rel in sys.argv[2:]:
    try:
        os.makedirs(rel, exist_ok=True)
        print(rel)
    except OSError:
        pass
"""


def _agent_outputs(home: Path | None) -> list[tuple[str, str]]:
    """(host folder, container path) for each agent output folder (alongside.AGENT_OUTPUT_DIRS) of a containerised
    main agent. The agent reports MEDIA:/opt/data/cache/images/x.png, so the Agent Service gets each folder read-only
    at that same path. Nothing when the agent's home is not there (no hermes-agent app). A missing folder is made
    (empty) first: the agent makes cache/images only on its first picture, after the Agent Service started."""
    from .alongside import AGENT_OUTPUT_DIRS
    if home is None or not Path(home).is_dir():
        return []
    if not _SAFE.fullmatch(str(home)):
        raise ValueError(f"path {str(home)!r} has characters a compose file can't carry safely")
    pid = rootless_pid() if Path(home).stat().st_uid != os.getuid() else None
    if pid:   # rootless Docker: the agent's home is its container user's, closed to the owner outside the namespace
        r = _run([*userns_exec(pid), sys.executable, "-c", _MAKE_OUTPUTS, str(home), *AGENT_OUTPUT_DIRS])
        return [(f"{home}/{rel}", f"{AGENT_HOME_MOUNT}/{rel}") for rel in AGENT_OUTPUT_DIRS if rel in r.stdout.splitlines()]
    from . import agent_files
    if agent_files.foreign(Path(home)):   # another account's: made in the agent's container (#2058)
        try:
            made = agent_files.do(home, "make_dirs", names=list(AGENT_OUTPUT_DIRS))["made"]
        except (OSError, ValueError):
            made = []
        return [(f"{home}/{rel}", f"{AGENT_HOME_MOUNT}/{rel}") for rel in made]
    out = []
    for rel in AGENT_OUTPUT_DIRS:
        d = Path(home) / rel
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if d.is_dir():
            out.append((str(d), f"{AGENT_HOME_MOUNT}/{rel}"))
    return out


def overlay(p: dict, service: str, agent_home: Path | None = None) -> dict:
    """The Agent Service's block: where the helper's socket and token are, and agents on the shared network. With
    the main agent's home (`agent_home()`, a containerised agent), also its output folders, read-only, and the
    artifact roots naming them, so the files it sends in chat are found."""
    for v in (str(p["sock_dir"]), str(p["token"])):
        if not _SAFE.fullmatch(v):
            raise ValueError(f"path {v!r} has characters a compose file can't carry safely")
    env = {"WIZARD_AGENT_RUNTIME_URL": f"unix:{SOCKET_MOUNT}/runtime.sock",
           "WIZARD_AGENT_RUNTIME_TOKEN_FILE": TOKEN_MOUNT,
           "WIZARD_AGENT_UPSTREAM": "network"}
    vols = [f"{p['sock_dir']}:{SOCKET_MOUNT}:ro", f"{p['token']}:{TOKEN_MOUNT}:ro"]
    outs = _agent_outputs(agent_home)
    if outs:
        vols += [f"{src}:{dst}:ro" for src, dst in outs]
        env[ARTIFACT_ROOTS] = ":".join([RECIPE_ROOTS[0], *(dst for _, dst in outs), *RECIPE_ROOTS[1:]])
    return {"service": service, "environment": env, "volumes": vols}


def _block(p: dict, runtipi_root, store: str, app_id: str) -> dict:
    """The block with the agent's output folders. When the override already sets WIZARD_AGENT_ARTIFACT_ROOTS outside
    this block (an owner's hand fix), write_overlay would refuse the whole block over the clash and leave the runtime
    unwired: keep their setting as it is and write the block without the folders."""
    block = overlay(p, app_id, agent_home(runtipi_root, store))
    if ARTIFACT_ROOTS not in block["environment"]:
        return block
    try:
        _bb.render(_bb.override_path(runtipi_root, store, app_id), block, MARK)
    except ValueError as e:
        if "hand-written" in str(e) and ARTIFACT_ROOTS in str(e):
            return overlay(p, app_id)
        raise
    return block


def sync_app(home, runtipi_root, store: str, app_id: str, wizard_home=None) -> bool:
    """Keep the block in an Agent Service app's override while this command manages the helper (called when the app
    is (re)installed, so a reinstall never drops it). True when the file changed."""
    p = paths(home, wizard_home)
    try:
        st = json.loads(p["status"].read_text())
    except (OSError, ValueError):
        return False
    if st.get("state") != "ready" or st.get("app") != app_id:
        return False
    return _bb.write_overlay(_bb.override_path(runtipi_root, store, app_id), _block(p, runtipi_root, store, app_id), MARK)


def healthy(p: dict, timeout: float = 3.0) -> bool:
    """GET /healthz over the socket with the token answers 200."""
    try:
        token = p["token"].read_text().strip()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(str(p["socket"]))
        s.sendall(f"GET /healthz HTTP/1.0\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n\r\n".encode())
        data, deadline = b"", time.monotonic() + timeout
        while len(data) < 65536 and time.monotonic() < deadline:   # read the whole answer: closing early
            chunk = s.recv(4096)                                     # leaves a BrokenPipeError in the helper's log
            if not chunk:
                break
            data += chunk
        s.close()
        head = data[:64].decode("latin-1", "replace")
        return head.startswith("HTTP/1.") and head.split(" ", 2)[1] == "200"
    except (OSError, IndexError):
        return False


def install(wizard_home: Path, runtipi_root: Path, app_ids, store: str = "wizardapps", alongside_box: bool = False,
            apply: bool = True, home: Path | None = None, systemctl=None, wait_s: float = 10.0,
            reads_unix=None, rootless: bool | None = None, switched: bool = False, uses_helper=None) -> dict:
    """Install or update the helper and wire the one Agent Service app to it. Returns the status (also saved).
    `switched`: this box just left alongside mode, which took the Agent Service's settings for a hand-installed helper
    away. One it no longer names serves nobody, so it is set aside instead of kept (#1917)."""
    import time
    p = paths(home, wizard_home)
    sc = systemctl or (lambda *a: _run(["systemctl", "--user", *a], 60))

    aside: dict = {}

    def done(state, **kw):
        res = {"state": state, **kw, **aside}
        if apply:
            p["status"].parent.mkdir(parents=True, exist_ok=True)
            tmp = p["status"].with_name(p["status"].name + ".tmp")
            tmp.write_text(json.dumps(res, indent=2) + "\n")
            tmp.replace(p["status"])
        return res

    if os.environ.get("WIZARD_AGENT_RUNTIME", "").strip() == "0":
        return done("skipped", reason="WIZARD_AGENT_RUNTIME=0")
    if alongside_box:
        return done("skipped", reason=("alongside box: WizardOS updates install and change no helper here; one you installed yourself "
                                       "stays as it is. Your agent runs on this box, so it can use the box's own tools "
                                       "(adb for a USB phone) directly"))
    ids = sorted(app_ids)
    if len(ids) != 1:
        return done("skipped", reason=f"needs exactly one installed Agent Service app, found {ids or 'none'}")
    app_id = ids[0]
    by_hand = hand_installed(p)
    if by_hand:
        uses = (uses_helper or service_uses_helper)(store, app_id) if switched else True
        if uses is None:   # not "kept": that would end the switch, and the next bootstrap can tell
            return done("skipped", app=app_id, reason="its Agent Service could not be read, so your hand-installed "
                        "helper was left as it is; 'wam bootstrap' tries again")
        if uses:
            return done("kept", app=app_id, reason=kept_reason(p))
    ok = (reads_unix or service_reads_unix)(store, app_id)
    if not ok:
        # Never point an Agent Service at a socket it can't read: it would not start at all. Take back a block an
        # earlier run wrote (a newer image went back), and wire it on the first run after the image has the client.
        try:
            removed = apply and _bb.write_overlay(_bb.override_path(runtipi_root, store, app_id), None, MARK)
        except ValueError as e:
            return done("failed", app=app_id, reason=str(e)[:300])
        why = ("its Agent Service could not be read (not installed or no container yet)" if ok is None else
               "the installed Agent Service is older than wizard-agent-service#593 and can't use the helper's socket")
        return done("skipped", app=app_id, reason=f"{why}; rerun after the Agent Service updates",
                    override_changed=bool(removed))
    if rootless is None:
        from .alongside import docker_rootless
        rootless = docker_rootless()
    other = None if rootless else foreign_writer(agents_dir(runtipi_root, store, app_id))
    if other is not None:
        # Wiring it anyway would look connected while every agent it creates stays unreadable to the helper; a
        # plain refusal keeps private first's runtime_unavailable answer visible and logged instead.
        try:
            removed = apply and _bb.write_overlay(_bb.override_path(runtipi_root, store, app_id), None, MARK)
        except ValueError as e:
            return done("failed", app=app_id, reason=str(e)[:300])
        return done("failed", app=app_id, override_changed=bool(removed),
                    reason=(f"the Agent Service writes its agent folders as uid {other} and this user is uid {os.getuid()}, "
                            "so the helper could not read them; not wired"))
    try:
        repo, ref, pinned = pinned_source()
    except (ValueError, OSError) as e:
        return done("failed", app=app_id, reason=str(e))
    if len(str(p["socket"]).encode()) > 100:
        return done("failed", app=app_id, reason=f"the socket path {p['socket']} is too long for a Unix socket")
    if not apply:
        return done("dry-run", app=app_id, repo=repo, ref=ref, pinned=pinned)
    try:
        commit = fetch(repo, ref, p["src"])
    except (ValueError, OSError, subprocess.TimeoutExpired) as e:
        return done("failed", app=app_id, reason=str(e)[:300])
    if not supports_socket(p["src"] / "ops/agent-runtime"):
        return done("skipped", app=app_id, commit=commit,
                    reason="this release's Agent Service has no socket listener yet (wizard-agent-service#593)")
    try:
        p["releases"].mkdir(parents=True, exist_ok=True)
        _rel, moved = stage_release(p, commit)
        token_new = ensure_token(p)
        p["sock_dir"].mkdir(parents=True, exist_ok=True)
        os.chmod(p["sock_dir"], 0o711)   # the container user only needs to reach the socket inside
        text = unit_text(p, sys.executable, Path(__file__).resolve().parents[1], agents_dir(runtipi_root, store, app_id), Path(runtipi_root),
                         TINFOIL_VOLUME if supports_tinfoil_volume(p["current"]) else "",
                         tinfoil_key_file(runtipi_root, store) if supports_tinfoil_json(p["current"]) else None,
                         rootless=rootless, docker_bin=docker_dir())
    except (ValueError, OSError) as e:
        return done("failed", app=app_id, commit=commit, reason=str(e)[:300])
    p["units"].mkdir(parents=True, exist_ok=True)
    unit = p["units"] / UNIT
    try:
        if by_hand:
            aside["set_aside"] = set_aside(p, sc)
    except OSError as e:
        return done("failed", app=app_id, commit=commit,
                    reason=f"could not set the hand-installed helper aside: {e}"[:300])
    unit_changed = not unit.is_file() or unit.read_text() != text
    if unit_changed:
        tmp = unit.with_name(UNIT + ".tmp")
        tmp.write_text(text)
        tmp.replace(unit)
    sc("daemon-reload")
    if (r := sc("enable", UNIT)).returncode:
        return done("failed", app=app_id, commit=commit, reason=f"systemctl enable failed: {(r.stderr or r.stdout).strip()[-200:]}")
    sc("restart" if unit_changed or moved or token_new else "start", UNIT)
    deadline = time.monotonic() + wait_s
    up = healthy(p)
    while not up and time.monotonic() < deadline:
        time.sleep(0.5)
        up = healthy(p)
    if not up:
        return done("failed", app=app_id, commit=commit,
                    reason=f"the helper did not answer on its socket (systemctl --user status {UNIT})")
    try:
        changed = _bb.write_overlay(_bb.override_path(runtipi_root, store, app_id), _block(p, runtipi_root, store, app_id), MARK)
    except ValueError as e:
        return done("failed", app=app_id, commit=commit, reason=str(e)[:300])
    # a new token reaches a running Agent Service only through a recreate (its bind mount still holds the old file)
    return done("ready", app=app_id, commit=commit, pinned=pinned, override_changed=changed or token_new,
                token_replaced=token_new, socket=str(p["socket"]))


def describe(res: dict) -> str:
    line = f"agent runtime: {res.get('state')}"
    if res.get("commit"):
        line += f" (wizard-agent-service {res['commit'][:12]})"
    if res.get("reason"):
        line += f": {res['reason']}"
    if res.get("set_aside"):
        line += f"; your hand-installed helper is stopped and kept as {', '.join(res['set_aside'])}"
    if res.get("restart"):
        line += f"; Agent Service {res['restart']}"
    return line
