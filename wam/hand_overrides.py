"""Box overrides written by hand: retired by the update, never by hand (wizard-os#805).

A Runtipi user-config compose override (<runtipi>/user-config/<store>/<app>/docker-compose.yml) is the box-local way
to change how an app runs, and the App Manager writes its own marked blocks there (`x-wizard-*`). Three hand-written
ones were found on a live box; each is now either gone or an official behaviour, and every installer run (fresh or
upgrade, `wam bootstrap`) retires them, so no box depends on a hand edit:

1. `wizard-shell` (the pre-split bundle): a lock-down override for a backup box left behind on a box that no longer
   runs the bundle. When the bundle is not installed its override is moved aside: a later install of the bundle
   would otherwise start locked down for reasons nobody remembers.
2. `hermes-agent`: a published Hermes API port (container port 8642, e.g. 127.0.0.1:18642) so a second WizardOS shell
   on the box could reach it. No second shell is used; the App Manager never publishes the agent's API, so any such
   port entry is removed (only that entry; the App Manager's own blocks stay as they are).
3. `second-hand`: a bind mount of a host marketplace ledger folder over the app's ledger. Second Hand owns its data
   in its own app-data folder (`DATA_DIR/ledger`, `/data/private/ledger` in the app): once, the host folder is
   copied there under the ledger's own lock (the app stopped), the host folder is renamed aside and replaced by a
   link to the app's folder (so host scripts that write the ledger keep working), and the mount is removed.

Every other override is found by `report` (#1582: a Notifications override ran a hand copy of front.py from app-data,
so the released fix never ran, and this command said `[]`): it reads each app's override, takes out what the App
Manager writes there itself, and lists what is left with the app id and file. It is `serious` when it replaces the
app's code: `command`, `entrypoint` or `build`, a box-only image, a mount over the shipped source (`/app`), or a mount
of code (a code file, or a folder in app-data holding code). On a standard box wam/hand_retire.py then retires it,
since no agent there can reach these files (#1919); on an alongside box the owner's agent does.

Nothing is deleted. A removed entry is undone by putting back `docker-compose.yml.hand-<stamp>` (the original file,
kept beside it); the moved ledger by deleting the link and renaming the `*.moved-to-second-hand-<stamp>` folder back.
What was done is recorded in ~/.wizard-os/hand-overrides.json. Each step only acts on what it recognises; anything
else (a file that does not parse, a clash) is reported and left exactly as it was.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import shutil
import sys
import time
from pathlib import Path

from .network import _Tagged

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

SHELL_BUNDLE = "wizard-shell"
AGENT_APP = "hermes-agent"
HERMES_API_PORT = 8642
SECOND_HAND = "second-hand"
LEDGER_IN_APP = "/data/private/ledger"   # the recipe's DATA_DIR=/data/private and ${APP_DATA_DIR}/data:/data
LEDGER_ON_HOST = ("data", "private", "ledger")   # the same folder under app-data/<store>/second-hand
STATE_FILE = "hand-overrides.json"
STOP_WAIT_S = 180


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def override_path(runtipi_root, store: str, app_id: str) -> Path:
    return Path(runtipi_root) / "user-config" / store / app_id / "docker-compose.yml"


def _aside_name(path: Path, stamp: str) -> Path:
    """`docker-compose.yml.hand-<stamp>`: Runtipi reads only docker-compose.yml, so the copy beside it is inert."""
    dst = path.with_name(f"{path.name}.hand-{stamp}")
    n = 1
    while dst.exists():
        n += 1
        dst = path.with_name(f"{path.name}.hand-{stamp}-{n}")
    return dst


def _inner(path: Path) -> str:
    """An override's path inside the runtipi container (<root>/user-config/<store>/<app>/<file>)."""
    from .gateway_keys import RuntipiFiles
    return RuntipiFiles(path.parents[3])._inner(path)


def _as_root(script: str, *paths: Path) -> None:
    """Runtipi's user-config is root's on some boxes, and wam runs as the owner: do it in the runtipi container."""
    from .app_rename import _ok, _sh
    _ok(_sh(script, *[_inner(p) for p in paths]), f"change {paths[0]}")


def _move(src: Path, dst: Path) -> None:
    try:
        os.replace(src, dst)
    except PermissionError:
        _as_root('mv -f "$1" "$2"', src, dst)


def _keep_original(path: Path, stamp: str) -> Path:
    dst = _aside_name(path, stamp)
    try:
        shutil.copy2(path, dst)
    except PermissionError:
        _as_root('cp -p "$1" "$2"', path, dst)
    return dst


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".wam-tmp")
    try:
        tmp.write_text(text)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        tmp.replace(path)
    except PermissionError:
        from .app_rename import rt_write
        rt_write(_inner(path), text.encode())


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except PermissionError:
        from .gateway_keys import RuntipiFiles
        return (RuntipiFiles(path.parents[3]).read(path) or b"").decode()


def _load(path: Path):
    """(text, doc) of an override; raises ValueError when it does not parse as a mapping."""
    from .network import load_yaml
    text = _read(path)
    try:
        doc = load_yaml(text) or {}
    except Exception as e:  # noqa: BLE001 - yaml raises many kinds
        raise ValueError(f"{path} does not parse ({str(e)[:80]}); left as it is") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{path} is not a compose mapping; left as it is")
    return text, doc


def _rewrite(path: Path, doc: dict, stamp: str) -> dict:
    """Keep the original beside it, then write `doc` (or move the whole file aside when nothing is left). The comment
    lines on top stay: some App Manager files are recognised by them (WHOLE_FILE_HEADERS)."""
    from .network import dump_yaml
    services = doc.get("services")
    if isinstance(services, dict):
        for name in [n for n, s in services.items() if s == {}]:
            del services[name]
        if not services:
            del doc["services"]
    if not doc:
        dst = _aside_name(path, stamp)
        _move(path, dst)
        return {"moved_aside": str(dst)}
    head = "".join(itertools.takewhile(lambda line: line.startswith("#"), _read(path).splitlines(keepends=True)))
    kept = _keep_original(path, stamp)
    _write(path, head + dump_yaml(doc))
    return {"rewritten": str(path), "original": str(kept)}


# ---------------------------------------------------------------- 1. the pre-split bundle's leftover override

def shell_bundle(runtipi_root, store: str, installed: set[str], *, dry_run: bool = False,
                 stamp: str | None = None) -> dict | None:
    p = override_path(runtipi_root, store, SHELL_BUNDLE)
    if not p.is_file() or SHELL_BUNDLE in installed:
        return None
    if dry_run:
        return {"app": SHELL_BUNDLE, "would": "move its override aside (the bundle is not installed)"}
    dst = _aside_name(p, stamp or _stamp())
    _move(p, dst)
    return {"app": SHELL_BUNDLE, "moved_aside": str(dst), "why": "the pre-split bundle is not installed"}


# ---------------------------------------------------------------- 2. a published Hermes API port

def _container_port(entry) -> int | None:
    """The container port of one compose `ports` entry (short "[ip:][host:]container[/proto]" or long form)."""
    if isinstance(entry, dict):
        target = entry.get("target")
    elif isinstance(entry, (str, int)):
        target = str(entry).split("/", 1)[0].rsplit(":", 1)[-1]
    else:
        return None
    try:
        return int(str(target).strip())
    except (TypeError, ValueError):
        return None   # a range or a variable: not ours to judge


def agent_port(runtipi_root, store: str, *, dry_run: bool = False, stamp: str | None = None) -> dict | None:
    p = override_path(runtipi_root, store, AGENT_APP)
    if not p.is_file():
        return None
    _, doc = _load(p)
    removed = []
    for name, svc in (doc.get("services") or {}).items() if isinstance(doc.get("services"), dict) else []:
        ports = svc.get("ports") if isinstance(svc, dict) else None
        tagged = isinstance(ports, _Tagged) and isinstance(ports.value, list)   # `!override [...]` / `!reset []`
        entries = ports.value if tagged else ports
        if not isinstance(entries, list):
            continue
        keep = [e for e in entries if _container_port(e) != HERMES_API_PORT]
        if len(keep) == len(entries):
            continue
        removed += [f"{name}: {e}" for e in entries if e not in keep]
        if tagged:   # the tag stays: `!override` still means "only these ports", now without the API
            svc["ports"] = _Tagged(ports.tag, keep)
        elif keep:
            svc["ports"] = keep
        else:
            del svc["ports"]
    if not removed:
        return None
    if dry_run:
        return {"app": AGENT_APP, "would": "remove the published Hermes API port", "ports": removed}
    return {"app": AGENT_APP, "removed_ports": removed, **_rewrite(p, doc, stamp or _stamp())}


# ---------------------------------------------------------------- 3. Second Hand's host ledger mount

def _env_get(env, key: str):
    if isinstance(env, dict):
        return env.get(key)
    if isinstance(env, list):
        for e in env:
            if isinstance(e, str) and e.split("=", 1)[0] == key:
                return e.split("=", 1)[1] if "=" in e else None
    return None


def _env_drop(svc: dict, key: str) -> None:
    env = svc.get("environment")
    if isinstance(env, dict):
        env.pop(key, None)
    elif isinstance(env, list):
        svc["environment"] = [e for e in env if not (isinstance(e, str) and e.split("=", 1)[0] == key)]
    if svc.get("environment") in ({}, []):
        del svc["environment"]


def _bind(entry) -> tuple[str, str] | None:
    """(host source, container target) of a bind mount entry with an absolute host path, else None."""
    if isinstance(entry, dict):
        if entry.get("type") not in (None, "bind"):
            return None
        src, dst = entry.get("source"), entry.get("target")
    elif isinstance(entry, str) and ":" in entry:
        parts = entry.split(":")
        if len(parts) < 2:
            return None
        src, dst = parts[0], parts[1]
    else:
        return None
    if not isinstance(src, str) or not isinstance(dst, str) or not src.startswith("/"):
        return None
    return src, dst.rstrip("/") or "/"


def _ledger_mount(doc: dict):
    """(service name, volume entry, host folder) of the bind mount over Second Hand's ledger, else None."""
    hits = []
    for name, svc in (doc.get("services") or {}).items() if isinstance(doc.get("services"), dict) else []:
        if not isinstance(svc, dict) or not isinstance(svc.get("volumes"), list):
            continue
        target = (_env_get(svc.get("environment"), "LEDGER_DIR") or LEDGER_IN_APP).rstrip("/")
        for v in svc["volumes"]:
            b = _bind(v)
            if b and b[1] == target:
                hits.append((name, v, Path(b[0])))
    if len(hits) > 1:
        raise ValueError("more than one host folder is mounted over Second Hand's ledger; left as it is")
    return hits[0] if hits else None


def _files(root: Path) -> dict[str, int]:
    out = {}
    for dirpath, dirs, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            if not p.is_symlink():
                out[str(p.relative_to(root))] = p.stat().st_size
    return out


def _writable(dest: Path) -> bool:
    """dest (made if missing) can take new files from this user."""
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return os.access(dest, os.W_OK | os.X_OK)


def _open_as_root(runtipi_root, dest: Path) -> None:
    """mkdir + a+rwx on Second Hand's ledger folder inside the runtipi container (what Runtipi's app-data walk does
    on every install/update). Only that one folder, never through a link."""
    from .app_rename import _ok, _sh, app_data_dir
    rel = Path(dest).relative_to(Path(runtipi_root) / "app-data")
    inner = app_data_dir().rstrip("/") + "/" + rel.as_posix()
    _ok(_sh('[ ! -L "$1" ] || exit 3; mkdir -p "$1" && [ ! -L "$1" ] && chmod 0777 "$1"', inner),
        f"open {inner}")


def _copy_into(src: Path, dest: Path) -> None:
    """Copy src's contents into the existing dest without touching dest itself (it can be root's: copytree's
    copystat on it fails, seen on a real box), links kept as links. ledger.lock is not copied (see the caller)."""
    for child in src.iterdir():
        if child.name == "ledger.lock":
            continue
        target = dest / child.name
        if child.is_dir() and not child.is_symlink():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target, follow_symlinks=False)


def _app_uid(runtipi_root, store: str) -> int:
    try:
        return int(json.loads((Path(runtipi_root) / "apps" / store / SECOND_HAND / "config.json").read_text())["uid"])
    except (OSError, ValueError, KeyError, TypeError):
        return 1000


def _open_up(root: Path) -> None:
    """What Runtipi's own app-data walk does on install/update (a+rwx folders, a+rw files), for a copy the app's
    user (another uid) must write. Never follows links."""
    for dirpath, dirs, files in os.walk(root):
        if Path(dirpath) == root:   # the top folder can be root's (777 by then): not ours to change
            with contextlib.suppress(PermissionError):
                os.chmod(dirpath, 0o777)
        else:
            os.chmod(dirpath, 0o777)
        for f in files:
            p = Path(dirpath) / f
            if not p.is_symlink():
                os.chmod(p, (p.stat().st_mode & 0o777) | 0o666)


@contextlib.contextmanager
def _ledger_lock(folder: Path):
    """The same exclusive lock Second Hand and the host scripts take for every load -> change -> save."""
    if fcntl is None:
        yield
        return
    with open(folder / "ledger.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _status(rt, urn: str) -> str | None:
    try:
        return ((rt.app(urn) or {}).get("app") or {}).get("status")
    except Exception:  # noqa: BLE001
        return None


def second_hand(runtipi_root, store: str, rt=None, *, dry_run: bool = False, stamp: str | None = None) -> dict | None:
    p = override_path(runtipi_root, store, SECOND_HAND)
    if not p.is_file():
        return None
    _, doc = _load(p)
    hit = _ledger_mount(doc)
    if not hit:
        return None
    name, entry, src = hit
    dest = Path(runtipi_root) / "app-data" / store / SECOND_HAND / Path(*LEDGER_ON_HOST)
    base = {"app": SECOND_HAND, "from": str(src), "to": str(dest)}
    if src.is_symlink() or not src.is_dir():
        return {**base, "skipped": "the mounted host folder is missing or already a link; left as it is"}
    if (dest / "ledger.json").exists() or (dest.is_dir() and any(dest.iterdir())):
        return {**base, "skipped": "Second Hand's own ledger folder is not empty; left as it is (move it by hand)"}
    if not os.access(src.parent, os.W_OK | os.X_OK):
        return {**base, "skipped": "no write access to the host ledger's folder; left as it is"}
    probe = dest
    while not probe.exists():
        probe = probe.parent
    if (src / "ledger.lock").exists() and os.stat(src / "ledger.lock").st_dev != os.stat(probe).st_dev:
        # the lock file is hard-linked into the new folder (one lock for the app and the host scripts across the
        # switch); that needs one filesystem
        return {**base, "skipped": "the host ledger is on another disk than the app's data; left as it is"}
    urn = f"{SECOND_HAND}:{store}"
    was = _status(rt, urn) if rt is not None else None
    if was not in ("running", "stopped"):   # starting, updating, ...: containers may be live; next run (Codex P1)
        return {**base, "skipped": f"Second Hand is {was or 'not readable'}; tried again on the next update"}
    if dry_run:
        return {**base, "would": "move the host ledger into Second Hand's own data folder"}
    made_dest = not dest.exists()
    if not _writable(dest):
        # The hand mount made Docker create the folder as root (755; Runtipi's own walk later makes it 777 but
        # keeps root as owner), and wam runs as the owner: open it the way Runtipi does, as root in its container.
        try:
            _open_as_root(runtipi_root, dest)
        except Exception as e:  # noqa: BLE001
            return {**base, "skipped": f"Second Hand's data folder is not writable ({str(e)[:120]}); left as it is"}
        if not _writable(dest):
            return {**base, "skipped": "Second Hand's data folder is not writable; left as it is"}
    stamp = stamp or _stamp()
    if was == "running":
        try:
            rt.stop(urn)
            now = rt.wait_status(urn, {"stopped"}, timeout=STOP_WAIT_S)
            if now != "stopped":
                raise RuntimeError(f"still {now}")
        except Exception as e:  # noqa: BLE001 - it did not stop: change nothing, and leave it running
            return {**base, "error": f"could not stop it first ({str(e)[:160]})", "start": _start(rt, urn)}
    aside = src.with_name(f"{src.name}.moved-to-second-hand-{stamp}")
    done: list[str] = []
    kept = None
    try:
        with _ledger_lock(src):
            done.append("copied")   # from here on, a failure removes what was copied
            _copy_into(src, dest)
            if (src / "ledger.lock").exists():
                # the SAME lock inode in both places (Codex P1): a host script already waiting on the old path's
                # lock excludes the app's later saves, which lock dest/ledger.lock
                os.link(src / "ledger.lock", dest / "ledger.lock")
            if _files(src) != _files(dest):
                raise OSError("the copy does not match the host folder")
            os.rename(src, aside)
            done.append("renamed")
            os.symlink(dest, src)
            done.append("linked")
        if os.getuid() != _app_uid(runtipi_root, store):
            _open_up(dest)
        svc = doc["services"][name]
        svc["volumes"] = [v for v in svc["volumes"] if v is not entry]
        if not svc["volumes"]:
            del svc["volumes"]
        _env_drop(svc, "LEDGER_DIR")
        kept = _rewrite(p, doc, stamp)
        done.append("override")
    except Exception as e:  # noqa: BLE001 - undo every step, then report
        if "linked" in done:
            os.unlink(src)
        if "renamed" in done:
            os.rename(aside, src)
        if "copied" in done:   # dest was empty before: everything in it is this run's copy
            for child in dest.iterdir():
                shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
            if made_dest:
                with contextlib.suppress(OSError):
                    dest.rmdir()
        if was == "running":
            _start(rt, urn)
        return {**base, "error": f"{type(e).__name__}: {e}"[:300], "rolled_back": True}
    started = _start(rt, urn) if was == "running" else None
    return {**base, "moved": True, "host_folder_kept_as": str(aside), "host_link": str(src), **(kept or {}),
            **({"start": started} if started else {})}


def _start(rt, urn: str) -> str | None:
    try:
        rt.start(urn)
        return "started"
    except Exception as e:  # noqa: BLE001
        return f"error: {str(e)[:160]}"


# ---------------------------------------------------------------- all three

def installed_ids(rt, store: str) -> set[str]:
    out = set()
    for row in rt.installed() or []:
        app = row.get("app") or {}
        if app.get("appStoreSlug") == store and app.get("appName"):
            out.add(app["appName"])
    return out


def retire(runtipi_root, store: str, rt, home: Path | None = None, *, dry_run: bool = False) -> list[dict]:
    """Retire every hand-written override this module knows. Never raises: each step reports on its own."""
    stamp = _stamp()
    out = []
    try:
        installed = installed_ids(rt, store)
    except Exception as e:  # noqa: BLE001 - without the installed list the bundle step can't tell; skip only it
        installed = None
        out.append({"app": SHELL_BUNDLE, "skipped": f"installed apps not readable ({str(e)[:80]})"})
    steps = [("agent", lambda: agent_port(runtipi_root, store, dry_run=dry_run, stamp=stamp)),
             ("second-hand", lambda: second_hand(runtipi_root, store, rt, dry_run=dry_run, stamp=stamp))]
    if installed is not None:
        steps.insert(0, ("shell", lambda: shell_bundle(runtipi_root, store, installed, dry_run=dry_run, stamp=stamp)))
    for label, step in steps:
        try:
            res = step()
        except Exception as e:  # noqa: BLE001
            res = {"app": label, "error": f"{type(e).__name__}: {e}"[:300]}
        if res:
            out.append(res)
    if out and not dry_run and home is not None:
        _record(Path(home), stamp, out)
    return out


# ---------------------------------------------------------------- 4. every other hand-written override: found here

APP_SOURCE = "/app"   # where Wizard app images keep their shipped code
CODE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".rb", ".php", ".pl", ".go", ".jar", ".so"}
CODE_NAMES = {"package.json", "requirements.txt", "pyproject.toml", "Dockerfile"}
WHOLE_FILE_HEADERS = ("# Written by wam (alongside mode)", "# WAM private-provider internal bootstrap")
SERIOUS_KEYS = ("command", "entrypoint", "build")
# Unmarked additions the App Manager makes to the agent's engine (wam/agent_link.py, wam/builder_bundle.py)
WAM_TARGETS = ("/opt/wizard-os/skills", "/opt/wizard-files", "/opt/wizard-builder", "/media/Inbox")
WAM_ENV = ("WIZARD_FILES_ROOT", "WIZARD_BUILDER_ROOT")
AGENT_LOGIN_MARK = "x-wizard-agent-claude-login"   # ops/agent-runtime/agent_runtime.py in wizard-agent-service
LEFT = "reported only: the owner's agent retires it (move the file aside, then `wam app update <app>`)"
LEFT_STANDARD = "the next WizardOS update (or `wam hand-overrides`) puts the app back on its released version"
LEFT_FILES = "kept: without it the app no longer sees these files of the owner"


def _untag(x):
    return x.value if isinstance(x, _Tagged) else x


def _vol_parts(v) -> tuple[str, str]:
    """(source, target) of a compose volume entry, '' where absent."""
    if isinstance(v, dict):
        return str(v.get("source") or ""), str(v.get("target") or "")
    parts = str(v).split(":")
    return (parts[0], parts[1]) if len(parts) > 1 else ("", parts[0])


def _strip_agent_login(doc: dict) -> None:
    """The container beside a Claude agent that keeps its copy of the Claude sign-in (wizard-agent-service#1092: the
    agent runtime helper writes it). The agent's own mount and variable are in the mark like every other block's."""
    mark = doc.get(AGENT_LOGIN_MARK)
    svcs, tops = doc.get("services"), doc.get("volumes")
    if not isinstance(mark, dict) or not isinstance(svcs, dict):
        return
    seeder, agent = str(mark.get("seeder")), svcs.get(mark.get("service"))
    svcs.pop(seeder, None)
    if isinstance(agent, dict) and isinstance(agent.get("depends_on"), (list, dict)) and seeder in agent["depends_on"]:
        agent["depends_on"] = {k: v for k, v in agent["depends_on"].items() if k != seeder} \
            if isinstance(agent["depends_on"], dict) else [s for s in agent["depends_on"] if s != seeder]
        if not agent["depends_on"]:
            agent.pop("depends_on")
    if isinstance(tops, dict):
        for name in mark.get("logins") or []:
            tops.pop(name, None)
        if not tops:
            doc.pop("volumes")


def _strip_wam(doc: dict) -> dict:
    """The override without what the App Manager wrote into it (its marked blocks and its known mounts)."""
    from . import browser_boundary, network
    network.strip_overlay(doc)
    _strip_agent_login(doc)
    for key in [k for k in doc if isinstance(k, str) and k.startswith("x-wizard-") and isinstance(doc[k], dict)
                and isinstance(doc[k].get("service"), str)]:   # browser boundary, owner proof, private first, ...
        browser_boundary._strip(doc, key)
    svcs: dict = doc["services"] if isinstance(doc.get("services"), dict) else {}
    shares = (doc.get("x-wizard-shares") or {}).get("services") if isinstance(doc.get("x-wizard-shares"), dict) else {}
    jobs = (doc.get("x-wizard-jobs") or {}).get("services") if isinstance(doc.get("x-wizard-jobs"), dict) else []
    claude = doc.get("x-wizard-claude-login") if isinstance(doc.get("x-wizard-claude-login"), dict) else {}
    for name, s in list(svcs.items()):
        if not isinstance(s, dict):
            continue
        if s.get("x-wizard-release-pins"):
            svcs.pop(name)
            continue
        drop = set(WAM_TARGETS) | set((shares or {}).get(name) or [] if isinstance(shares, dict) else [])
        if name in (claude.get("services") or []):
            drop.add("/claude")
            if claude.get("user") and s.get("user") == claude.get("user"):
                s.pop("user")
        vols = _untag(s.get("volumes"))
        if isinstance(vols, list):
            keep = [v for v in vols if not any(_vol_parts(v)[1] == t or _vol_parts(v)[1].startswith(t + "/")
                                               for t in drop)]
            if keep:
                vols[:] = keep
            else:
                s.pop("volumes")
        env = _untag(s.get("environment"))
        if isinstance(env, dict):
            for k in WAM_ENV:
                env.pop(k, None)
        elif isinstance(env, list):
            env[:] = [e for e in env if str(e).split("=", 1)[0] not in WAM_ENV]
        if env in ({}, []):
            s.pop("environment")
        labels = s.get("labels")
        if name in (jobs or []) and isinstance(labels, dict):
            labels.pop("runtipi.managed", None)
            if not labels:
                s.pop("labels")
        if not s:
            svcs.pop(name)
    if isinstance(doc.get("services"), dict) and not doc["services"]:
        doc.pop("services")
    for k in [k for k in doc if isinstance(k, str) and k.startswith("x-")]:
        doc.pop(k)
    return doc


def _resolve_source(src: str, runtipi_root: Path, store: str, app_id: str) -> Path | None:
    """A volume source as a host path (Runtipi's own variables filled in), or None for a named volume."""
    import re
    app_data = Path(runtipi_root) / "app-data" / store / app_id
    names = {"APP_DATA_DIR": str(app_data), "ROOT_FOLDER_HOST": str(runtipi_root),
             "RUNTIPI_APP_DATA_PATH": str(runtipi_root)}
    src = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-[^}]*)?\}", lambda m: names.get(m.group(1), m.group(0)), src)
    return Path(src) if src.startswith("/") else None


def _holds_code(p: Path, depth: int = 2, budget: list | None = None) -> bool:
    """A code file, or a folder with code in its top two levels (at most 2000 entries looked at)."""
    budget = [2000] if budget is None else budget
    try:
        if p.is_file():
            return p.suffix in CODE_SUFFIXES or p.name in CODE_NAMES
        if not p.is_dir() or depth <= 0:
            return False
        for child in p.iterdir():
            budget[0] -= 1
            if budget[0] < 0:
                return False
            if not child.is_symlink() and _holds_code(child, depth - 1, budget):
                return True
    except OSError:
        return False
    return False


def _findings(name: str, s: dict, runtipi_root: Path, store: str, app_id: str, whole_wam: bool) -> list[str]:
    from .standard import _local_image, _resolve
    out = []
    for key in SERIOUS_KEYS:
        if key in s:
            out.append(f"{name}: replaces {key} ({str(_untag(s[key]))[:80]}): the app runs this, not its released code")
    if whole_wam:   # an App Manager file (alongside): only a hand-added command can replace the app's code there
        return out
    if "image" in s or s.get("pull_policy") == "never":
        img = _resolve(s.get("image", ""))
        if _local_image(img, s.get("pull_policy")):
            out.append(f"{name}: runs {img[:60] or 'its image'} built on this box, not the Store image")
    vols = _untag(s.get("volumes"))
    for v in vols if isinstance(vols, list) else []:
        why = _code_mount(v, runtipi_root, store, app_id)
        if why:
            out.append(f"{name}: {why}")
    return out


def _code_mount(v, runtipi_root: Path, store: str, app_id: str) -> str | None:
    """How one mount replaces the app's code, or None when it doesn't."""
    src, target = _vol_parts(v)
    target = target.rstrip("/") or "/"
    host = _resolve_source(src, runtipi_root, store, app_id)
    if target == APP_SOURCE or target.startswith(APP_SOURCE + "/"):
        return f"mounts {src or 'a volume'} over the shipped source at {target}"
    if host is not None and host.is_file() and _holds_code(host):
        return f"mounts the code file {src} at {target}"
    if host is not None and Path(runtipi_root) / "app-data" in host.parents and _holds_code(host):
        return f"mounts code from app-data ({src}) at {target}"
    return None


def _owner_files(v, runtipi_root: Path, store: str, app_id: str) -> bool:
    """A mount that shows the app a folder with files in it (or a named volume, which can't be looked into). Taking
    it out would leave the app looking healthy but empty, so it is never retired (#1919). A single file, a device, a
    socket or a missing or empty folder is a setting."""
    if _code_mount(v, runtipi_root, store, app_id):
        return False
    host = _resolve_source(_vol_parts(v)[0], runtipi_root, store, app_id)
    if host is None:
        return True
    try:
        return host.is_dir() and any(host.iterdir())
    except OSError:   # can't look: count it as the owner's
        return True


def _service_dicts(doc: dict) -> dict[str, dict]:
    svcs = doc.get("services")
    return {n: s for n, s in svcs.items() if isinstance(s, dict)} if isinstance(svcs, dict) else {}


def owner_mounts(left: dict, runtipi_root, store: str, app_id: str) -> list[tuple[str, str, str]]:
    """(service, source, target) of each mount in the hand-written part that shows the app the owner's own files."""
    out = []
    for name, s in _service_dicts(left).items():
        vols = _untag(s.get("volumes"))
        out += [(name, *_vol_parts(v)) for v in (vols if isinstance(vols, list) else [])
                if _owner_files(v, Path(runtipi_root), store, app_id)]
    return out


def _code_part(left: dict, runtipi_root: Path, store: str, app_id: str, keys_only: bool) -> dict:
    """Only what replaces the app's code in the hand-written part (`keys_only`: an App Manager file, see _findings)."""
    from .standard import _local_image, _resolve
    out = {}
    for name, s in _service_dicts(left).items():
        take = {k: s[k] for k in SERIOUS_KEYS if k in s}
        if not keys_only:
            if _local_image(_resolve(s.get("image", "")), s.get("pull_policy")):
                take.update({k: s[k] for k in ("image", "pull_policy") if k in s})
            vols = _untag(s.get("volumes"))
            code = [v for v in (vols if isinstance(vols, list) else []) if _code_mount(v, runtipi_root, store, app_id)]
            if code:
                take["volumes"] = code
        if take:
            out[name] = take
    return {"services": out} if out else {}


def _subtract(doc: dict, part: dict) -> None:
    """Take `part` (a piece of the same file) out of `doc`: mappings key by key, lists entry by entry."""
    for key, gone in part.items():
        if key not in doc:
            continue
        have, gone = _untag(doc[key]), _untag(gone)
        if isinstance(have, dict) and isinstance(gone, dict) and gone:
            _subtract(have, gone)
        elif isinstance(have, list) and isinstance(gone, list):
            have[:] = [x for x in have if x not in gone]
        else:
            del doc[key]
            continue
        if not have:
            del doc[key]


def without_hand_part(path: Path, runtipi_root, store: str, app_id: str) -> tuple[dict, dict] | None:
    """(the override without its hand-written part, that part), the App Manager's own lines kept. An override that
    shows the app the owner's own files loses only what replaces the app's code. None: nothing to take out, or a file
    that doesn't parse and holds App Manager lines too."""
    try:
        text, doc = _load(path)
    except ValueError:
        text = _read(path)
        return None if "x-wizard-" in text or "ritten by wam" in text else ({}, {"unreadable": text})
    whole_wam = text.lstrip().startswith(WHOLE_FILE_HEADERS)
    left = _strip_wam(_load(path)[1])
    if whole_wam or owner_mounts(left, runtipi_root, store, app_id):
        left = _code_part(left, Path(runtipi_root), store, app_id, whole_wam)
    if not left:
        return None
    _subtract(doc, left)
    for key in [k for k in doc if isinstance(k, str) and k.startswith("x-") and not k.startswith("x-wizard-")]:
        del doc[key]
    return doc, left


def _hand_keys(doc: dict) -> list[str]:
    out = [f"{k}" for k in doc if k != "services"]
    for name, s in (doc.get("services") or {}).items() if isinstance(doc.get("services"), dict) else []:
        out += [f"services.{name}.{k}" for k in s] if isinstance(s, dict) and s else [f"services.{name}"]
    return out


def report_app(runtipi_root, store: str, app_id: str) -> dict | None:
    """The hand-written part of one app's user-config override, or None when there is none (or only wam's)."""
    p = override_path(runtipi_root, store, app_id)
    if not p.is_file():
        return None
    base = {"app": app_id, "file": str(p)}
    try:
        text, doc = _load(p)
    except (OSError, ValueError) as e:
        return {**base, "serious": None, "reasons": [str(e)[:200]], "left": LEFT}
    whole_wam = text.lstrip().startswith(WHOLE_FILE_HEADERS)
    doc = _strip_wam(doc)
    reasons = []
    for name, s in (doc.get("services") or {}).items() if isinstance(doc.get("services"), dict) else []:
        if isinstance(s, dict):
            reasons += _findings(name, s, Path(runtipi_root), store, app_id, whole_wam)
    if whole_wam and not reasons:
        return None
    if not doc:
        return None
    files = [] if whole_wam else owner_mounts(doc, runtipi_root, store, app_id)
    row = {**base, "serious": bool(reasons), "reasons": reasons or ["changes how the app runs on this box only"],
           "hand_written": _hand_keys(doc)[:20], "left": LEFT}
    if files:
        row["owner_files"] = [f"{name}: {src} at {target}" for name, src, target in files]
    return row


def report(runtipi_root, store: str, skip: set[str] | frozenset = frozenset(), home=None) -> list[dict]:
    """Every app's hand-written user-config override (serious ones first). Never changes a file, never raises. With
    the Wizard `home` each row's `left` says what happens to it on this box."""
    from . import hand_retire
    base = Path(runtipi_root) / "user-config" / store
    try:
        apps = sorted(d.name for d in base.iterdir() if d.is_dir()) if base.is_dir() else []
    except OSError:
        return []
    rows = []
    for app_id in apps:
        if app_id in skip:
            continue
        try:
            row = report_app(runtipi_root, store, app_id)
        except Exception as e:  # noqa: BLE001 - one odd file never hides the others
            row = {"app": app_id, "file": str(override_path(runtipi_root, store, app_id)), "serious": None,
                   "reasons": [f"not read ({type(e).__name__}: {str(e)[:120]})"], "left": LEFT}
        if row:
            rows.append({**row, "left": hand_retire.what_happens(home, row)} if home else row)
    return sorted(rows, key=lambda r: r["serious"] is not True)


def doctor_row(runtipi_root, store: str, home=None) -> tuple[str, bool | None, str]:
    rows = report(runtipi_root, store, home=home)
    serious = [r for r in rows if r["serious"]]
    if not rows:
        return ("No hand-written app overrides", True, "every app runs as released (user-config holds only wam's own)")
    shown = serious or rows
    detail = "; ".join(f"{r['reasons'][0]} ({r['file']})" + (f", {r['left']}" if home else "") for r in shown[:4])
    more = f" (+{len(shown) - 4} more)" if len(shown) > 4 else ""
    text = (f"{len(rows)} app override(s) written by hand, {len(serious)} replace code: {detail}{more}; "
            "`wam hand-overrides --dry-run` lists them")
    return ("No hand-written app overrides", False if serious else None, text[:600])


def _record(home: Path, stamp: str, rows: list[dict]) -> None:
    p = home / STATE_FILE
    try:
        hist = json.loads(p.read_text()) if p.is_file() else []
    except (OSError, ValueError):
        hist = []
    hist = (hist if isinstance(hist, list) else [])[-19:] + [{"at": stamp, "steps": rows}]
    try:
        home.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(hist, indent=2) + "\n")
    except OSError as e:
        print(f"WARNING: {p} not written: {e}", file=sys.stderr)
