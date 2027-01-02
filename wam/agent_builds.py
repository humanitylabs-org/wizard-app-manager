"""Install what the owner's agent built on this Wizard, with one owner tap (#997; on for everyone).

The agent builds an app with `wam new` into its own `~/.wizard-os/dev/<id>`, which lives on this box at
`<app-data>/<store>/<agent app>/data/home/.wizard-os/dev/<id>`. The agent can't install anything itself (no Docker in
its container, and Store writes from the box are refused: store_install.from_box). It ends its build with an install
link (`wam build-link`) naming only the app id and the source hash; the owner taps Install on another device, and the
Store route (`POST /wizard-os-home/store-install/<id>`, the same owner gate as every Store install) sends the
selection `{"source": "build", "build": "<id>", "sha256": "<64 hex>", "operation": "install" | "update"}`.

Everything is resolved here, server-side: the folder is looked up by id in the data folders of the installed agent
apps (never a path from the request), copied into a snapshot, and only the snapshot is checked and installed:
  - its source hash must equal the link's (a file changed after the link was made: refused, nothing installed);
  - `wam check --proposal` must pass, the compose must ask for no host access (`wizardmd.compose_risks`), and nothing
    is built from the snapshot (inline packaging or ready images only);
then it is written into the Wizard store folder like a private GitHub app (private.write_recipe), pinned with
`.wizard-selection`, and installed or updated through the normal lifecycle (cli.install / app_updates.store_update).
On an alongside box (WizardOS next to a host Hermes, #1507) the agent is that host Hermes: its builds are in its user's
`~/.wizard-os/dev/<id>`, found from the box's own `alongside.json` (never a request), a real folder owned by that user.
The installed record `.wizard-source` says `{"source": "agent-build", "agent": <agent app>, "sha256": ...}`; it also
carries `repo: local/<id>` + `local: true`, the identity Remove app already knows for apps with no GitHub repo.


An app that is already installed from the App Store is never touched by a build of the same id: the build runs beside
it as its own copy `<id>-preview`, with its own address, port and data (wizard-health#42; see target_of / as_copy).
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

SOURCE = "agent-build"
SHA256 = re.compile(r"[a-f0-9]{64}")
SESSION = re.compile(r"[A-Za-z0-9_.:-]{1,128}")   # the chat a preview belongs to
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# Under <app-data>/<store>/<agent app>/: the agent's terminal HOME is /opt/data/home (the Hermes engine's data folder
# is mounted at /opt/data); a shell whose HOME is /opt/data itself writes one level up.
DEVS = (("data", "home", ".wizard-os", "dev"), ("data", ".wizard-os", "dev"))
MARKER = ".install-agent-builds.json"            # in each agent's dev folder: what `wam build-link` reads
CLOSED = "Your agent's files can't be read right now. Make sure your agent is running, then try again."
CHANGED = "The app changed since your agent offered it. Ask it for a new link."
CURRENT = "already current"


class BuildError(ValueError):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


# --- where the agents keep their builds -------------------------------------------------------------------------

def agents(c) -> list[str]:
    """Installed agent apps of the Wizard store: hermes-agent and every app whose recipe says wizard_type agent."""
    from . import cli
    out = []
    root = Path(c.runtipi_root) / "apps" / cli.STORE
    try:
        rows = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink() and ID.fullmatch(p.name))
    except OSError:
        return []
    for p in rows:
        try:
            cfg = json.loads((p / "config.json").read_text())
        except (OSError, ValueError):
            cfg = {}
        if p.name == "hermes-agent" or (isinstance(cfg, dict) and cfg.get("wizard_type") == "agent"):
            out.append(p.name)
    return out


def _real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _data_folder(c, agent: str) -> Path | None:
    """The agent app's data folder, when it and the app's folder are real ones."""
    from . import cli, packaging
    top = packaging.app_data_root(Path(c.runtipi_root)) / cli.STORE / agent
    return top / "data" if _real_dir(top) and _real_dir(top / "data") else None


# The next four work on an agent's data folder `data` as whoever may open it: agent_files.do runs them here, or inside
# the agent's container when the folder is another account's (#2071). A folder that can't be entered raises
# PermissionError, so "closed" never reads as "no build".

def dev_folders(data: Path, *, create: bool = False) -> dict[int, Path]:
    """The agent's `.../.wizard-os/dev` folders, by their place in DEVS, whose every part is a real folder: a symlink
    anywhere could point the App Manager at a folder outside the agent's own data. `create`: make the first one when
    its home exists (write_marker, so a fresh build finds its marker at once)."""
    out = {}
    for n, parts in enumerate(DEVS):
        p, ok = data, True
        for i, part in enumerate(parts[1:], 1):
            p = p / part
            if create and n == 0 and i >= 2 and not os.path.lexists(p):
                try:
                    p.mkdir()
                    p.chmod(0o777)   # like the rest of the agent's data folder: the agent's own user writes here
                except OSError:
                    pass
            try:
                ok = stat.S_ISDIR(os.lstat(p).st_mode)
            except (FileNotFoundError, NotADirectoryError):
                ok = False
            if not ok:
                break
        if ok:
            out[n] = p
    return out


def _plain(base: Path, build: str, uid: int | None = None) -> bool | None:
    """Whether `base`/`build` is a plain folder inside `base` (of account `uid`); None when it isn't there."""
    cand = base / build
    try:
        st = os.lstat(cand)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return stat.S_ISDIR(st.st_mode) and cand.resolve().is_relative_to(base.resolve()) and uid in (None, st.st_uid)


def look(data: Path, build: str) -> dict:
    """{place in DEVS: is it a plain folder} of the agent's builds named `build`."""
    found = {str(n): _plain(base, build) for n, base in dev_folders(data).items()}
    return {n: plain for n, plain in found.items() if plain is not None}


def read_source(data: Path, folder: str) -> dict:
    """{file: its bytes as base64} of the build in `folder` (below `data`)."""
    from .build_source import source_files
    root = (data / folder).resolve()
    return {p.relative_to(root).as_posix(): base64.b64encode(p.read_bytes()).decode() for p in source_files(root)}


def write_marker(data: Path, body: str) -> dict:
    """Write MARKER in the agent's dev folders; {"changed": [folder below `data`]}."""
    return {"changed": [str(base.relative_to(data)) for base in dev_folders(data, create=True).values()
                        if _write_marker(base, body)]}


def _write_marker(base: Path, body: str) -> bool:
    m = base / MARKER
    try:
        if os.path.islink(m):
            m.unlink()
        if m.is_file() and m.read_text() == body:
            return False
        tmp = base / f".{MARKER}.{os.getpid()}"
        tmp.write_text(body)
        tmp.chmod(0o644)
        tmp.replace(m)
        return True
    except OSError:
        return False


def _host_agent(c) -> tuple[str, int, list[Path]] | None:
    """(agent id, uid, homes) of the host Hermes an alongside box records in its own `alongside.json` (#1507), or None
    on any other box. Its agent runs as that user on the host, so `wam new` / `wam build-link` use that user's
    `~/.wizard-os/dev`; the App Manager runs as the same user, whose Wizard home is that same folder (WIZARD_OS_HOME
    may move it: both are looked at). Nothing here comes from a request."""
    from . import alongside
    home = getattr(c, "home", None)
    if not home:
        return None
    try:
        a = (alongside.load(Path(home)) or {}).get("agent") or {}
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(a, dict) or not a.get("hermes_home"):
        return None
    uid = a.get("uid")
    if not isinstance(uid, int) or isinstance(uid, bool):
        try:
            uid = os.stat(a["hermes_home"]).st_uid
        except (OSError, TypeError, ValueError):
            return None
    user_home = _user_home(uid, str(a["hermes_home"])) / ".wizard-os"
    homes = []   # the user's ~/.wizard-os must be a real folder; the App Manager's own home is its configuration
    for h in ([user_home] if _real_dir(user_home) else []) + [Path(home)]:
        h = Path(os.path.realpath(h))
        if h not in homes:
            homes.append(h)
    return str(a.get("id") or "host-hermes"), uid, homes


def _user_home(uid: int, hermes_home: str) -> Path:
    """The home folder of `uid` (the agent's terminal HOME), else the folder holding its Hermes home."""
    try:
        import pwd
        return Path(pwd.getpwuid(uid).pw_dir)
    except (ImportError, KeyError):
        return Path(hermes_home).parent


def host_dev_folders(c, *, create: bool = False) -> list[tuple[str, Path, int]]:
    """(agent id, dev folder, owner uid) of the alongside host agent: `<its Wizard home>/dev`, a real folder (never a
    symlink) owned by the recorded Hermes user, so no other account can plant a build there. `create`: make `dev`
    when this App Manager runs as that user (sync_markers, so a fresh build finds its marker at once)."""
    host = _host_agent(c)
    if not host:
        return []
    agent, uid, homes = host
    out = []
    for h in homes:
        p = h / "dev"
        if create and os.getuid() == uid and _real_dir(h) and not os.path.lexists(p):
            try:
                p.mkdir(mode=0o755)
            except OSError:
                pass
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and st.st_uid == uid:
            out.append((agent, p, uid))
    return out


def find(c, build: str) -> tuple[str, Path]:
    """(agent app, folder) of the build named `build`. Refuses an id no agent holds, a symlink, and the same id in
    two agents (which one the owner meant can't be told)."""
    if not isinstance(build, str) or not ID.fullmatch(build):
        raise BuildError("bad app id")
    from . import agent_files
    hits, links, closed = [], [], False
    for agent in agents(c):
        data = _data_folder(c, agent)
        try:
            seen = agent_files.do(data, "find_build", build=build) if data else {}
        except (OSError, ValueError) as e:
            print(f"WARNING: {agent}'s folder can't be searched for {build}: {str(e)[:200]}", file=sys.stderr)
            closed = True
            continue
        for n, parts in enumerate(DEVS):
            if str(n) in seen:
                (hits if seen[str(n)] else links).append((agent, data.joinpath(*parts[1:], build)))
    for agent, base, uid in host_dev_folders(c):
        plain = _plain(base, build, uid)
        if plain is not None:
            (hits if plain else links).append((agent, base / build))
    if len(hits) > 1:
        raise BuildError(f"Two copies of an app called {build} were built ({', '.join(a for a, _ in hits)}); "
                         f"ask the agent you meant to rename its copy.", 409)
    if not hits:
        if links:
            raise BuildError(f"{build} in {links[0][0]} is not a plain folder of that agent (a link, or another "
                             f"account's); nothing installed.", 400)
        if closed:
            raise BuildError(CLOSED, 503)
        raise BuildError(f"No agent on this Wizard has built an app called {build}.", 404)
    return hits[0]


# --- snapshot and checks ----------------------------------------------------------------------------------------

def snapshot(folder: Path, into: Path) -> tuple[Path, str]:
    """Copy the build's source files (build_source.source_files: no symlinks, no secrets, size limits) into `into`;
    returns (snapshot, its source hash). Everything after this reads only the snapshot."""
    from . import agent_files, work_engine
    from .build_source import source_files, source_hash
    snap = into / "source"
    snap.mkdir(parents=True)
    data = next((p for p in folder.parents if work_engine.is_engine_home(p)), None)
    try:
        if data and agent_files.foreign(data):
            files = agent_files.do(data, "read_build", folder=str(folder.relative_to(data)))
            for name, content in files.items():   # the agent's container answered: nothing may land outside `snap`
                if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts:
                    raise ValueError(f"bad file name {name!r}")
                dest = snap / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(base64.b64decode(content))
        else:
            root = folder.resolve()
            for p in source_files(folder):
                dest = snap / p.relative_to(root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, dest)
        return snap, source_hash(snap)
    except PermissionError as e:
        print(f"WARNING: {folder.name} can't be read: {str(e)[:200]}", file=sys.stderr)
        raise BuildError(CLOSED, 503) from None
    except ValueError as e:
        raise BuildError(f"Not installed: {e}") from None


def _errors(report: dict) -> list[str]:
    return [f"{r.get('rule')}: {r.get('detail')}".strip(": ") for r in report.get("rules") or []
            if not r.get("ok") and r.get("severity") != "warning"]


def check(snap: Path, build: str) -> tuple[dict, str, Path, dict, list[str]]:
    """(manifest, wizard.md text, config path, compose, problems) of the snapshot. `problems` empty = installable."""
    from . import builder, wizardmd
    import yaml
    problems: list[str] = []
    try:
        wtext = (snap / "wizard.md").read_text()
        d = wizardmd.front_matter(wtext)
    except (OSError, ValueError) as e:
        return {}, "", snap, {}, [f"wizard.md can't be read ({type(e).__name__})"]
    if not isinstance(d, dict) or d.get("id") != build:
        return d if isinstance(d, dict) else {}, wtext, snap, {}, [f"wizard.md id is not {build}"]
    try:
        report = builder.check_app(snap, proposal=True)
    except Exception as e:  # noqa: BLE001 - a checker crash is a failed check, never an install
        report = {"ok": False, "rules": [{"rule": "wam check", "ok": False, "severity": "error",
                                          "detail": f"{type(e).__name__}: {str(e)[:200]}"}]}
    if not report.get("ok"):
        problems += _errors(report) or ["wam check failed"]
    rt = d.get("runtime") or {}
    cfg_p, comp_p = snap / str(rt.get("config", "")), snap / str(rt.get("compose", ""))
    compose: dict = {}
    if (not rt.get("config") or not rt.get("compose") or not cfg_p.resolve().is_relative_to(snap.resolve())
            or not comp_p.resolve().is_relative_to(snap.resolve()) or not cfg_p.is_file() or not comp_p.is_file()):
        problems.append("wizard.md runtime.config/compose missing")
        return d, wtext, cfg_p, compose, problems
    ctext = comp_p.read_text()
    risks = [r for r in wizardmd.compose_risks(ctext) if not any(r in p for p in problems)]   # check_app may say it
    if risks:
        problems.append("it asks for host-level access: " + "; ".join(risks))
    try:
        compose = yaml.safe_load(ctext) or {}
    except yaml.YAMLError:
        problems.append("its compose file is not valid YAML")
        compose = {}
    if rt.get("package") == "build" or any(isinstance(s, dict) and s.get("build")
                                           for s in (compose.get("services") or {}).values()):
        problems.append("it builds an image from its own files (build:); only inline apps and ready-made "
                        "images can be installed from your agent's build")
    return d, wtext, cfg_p, compose, problems


def _pullable(compose: dict) -> list[str]:
    """Images Docker can't download without a login (none when there is no Docker CLI: the install says it then)."""
    from . import private
    docker = shutil.which("docker")
    if not docker:
        return []
    bad = []
    with tempfile.TemporaryDirectory() as cfg:   # an empty Docker config: no saved logins
        env = {**os.environ, "DOCKER_CONFIG": cfg}
        for img in private.images(compose):
            try:
                if subprocess.run([docker, "image", "inspect", img], capture_output=True, timeout=30).returncode == 0:
                    continue
                if subprocess.run([docker, "pull", "-q", img], capture_output=True, env=env, timeout=600).returncode:
                    bad.append(img)
            except (OSError, subprocess.SubprocessError):
                bad.append(img)
    return bad


def commit_of(sha256: str) -> str:
    """The 40-hex identity a build has where the store folder expects a commit (`.wizard-commit`, pins, Remove)."""
    return sha256[:40]


def installed(c, app_id: str) -> dict | None:
    """The installed app's agent-build record, or None when it is not installed or not an agent build."""
    from . import cli
    if not isinstance(app_id, str) or not ID.fullmatch(app_id):
        return None
    apps = os.path.realpath(os.path.join(str(c.runtipi_root), "apps", cli.STORE))
    record = os.path.realpath(os.path.join(apps, app_id, ".wizard-source"))
    if not record.startswith(apps + os.sep):   # an app id names one folder in the store, nothing else
        return None
    try:
        with open(record, encoding="utf-8") as f:
            src = json.loads(f.read())
    except (OSError, ValueError):
        return None
    return src if isinstance(src, dict) and src.get("source") == SOURCE else None


def _version(c, app_id: str) -> str | None:
    from . import app_updates, cli
    return app_updates._version_name(Path(c.runtipi_root) / "apps" / cli.STORE / app_id)


# --- the Install sheet's read -----------------------------------------------------------------------------------

def describe(c, build: str) -> dict:
    """GET _builds/<id>: what the sheet shows. Read-only (the snapshot is a throwaway copy)."""
    from . import cli
    agent, folder = find(c, build)
    with tempfile.TemporaryDirectory(prefix=".agent-build-") as tmp:
        snap, digest = snapshot(folder, Path(tmp))
        d, _, _, _, problems = check(snap, build)
    have = installed(c, build)
    ids = cli.installed_ids(c.runtipi())
    is_installed = build in ids
    runs = previews(c)
    return {"id": build, "agent": agent, "name": str(d.get("name") or build), "summary": str(d.get("summary") or ""),
            "version": str(d.get("version") or ""), "sha256": digest, "check": "failed" if problems else "ok",
            **({"problems": problems[:5]} if problems else {}),
            "installed": ({"sha256": have.get("sha256"), "version": _version(c, build)} if have and is_installed
                          else False),
            **({"preview": runs[build]} if build in runs else {}),
            # an app with this id that is NOT an agent build (from the Store): the sheet can't replace it, the build
            # runs beside it as `copy` (absent when it can't: a system app, an agent, or the copy's id is taken)
            **({"other_install": True} if is_installed and not have else {}),
            **({"copy": _copy_row(c, target, str(d.get("name") or build), ids, runs)}
               if (target := target_of(c, build, ids)) != build else {})}


# --- a build of an app that is already here from the App Store: its own copy ----------------------------------
# wizard-health#42: a preview used the app's own id, so a changed Health on a box with the Store's Health could only be
# refused, and "Open" showed the installed app. The Store app keeps its files, data and updates; nothing replaces it.
COPY = "-preview"
_ONE_ONLY = ("provides", "renamed_from", "replaces", "replaces_view", "system")   # what only the installed app may claim


def target_of(c, build: str, ids: set[str]) -> str:
    """The app id a build is installed as: its own, or `<id>-preview` while an app from the Store holds that id. Its
    own id again when a copy can't run (system apps, agents, the copy's id belongs to another app): refused then."""
    if build not in ids or installed(c, build):
        return build
    copy = build + COPY
    from . import cli, registry
    w = (registry.app_meta(Path(c.runtipi_root), cli.STORE, build) or {}).get("w") or {}
    if w.get("system") is True or w.get("type") == "agent" or not ID.fullmatch(copy):
        return build
    if copy in ids and (installed(c, copy) or {}).get("copy_of") != build:
        return build
    return copy


def copy_name(name: str) -> str:
    return f"{name} (your build)"


def _copy_row(c, copy: str, name: str, ids: set[str], runs: dict) -> dict:
    have = installed(c, copy) if copy in ids else None
    return {"id": copy, "name": copy_name(name),
            "installed": {"sha256": have.get("sha256"), "version": _version(c, copy)} if have else False,
            **({"preview": runs[copy]} if copy in runs else {})}


def _own_services(compose: dict, old: str, new: str) -> dict:
    """The compose file with the services named after the app following its new id. Other apps reach the installed app
    by that service name, so the copy must never answer to it. Fixed container and volume names, which the two would
    share, are dropped (Docker then names them per app)."""
    services = compose.get("services") or {}
    names = {s: new + s[len(old):] for s in services if s == old or s.startswith(old + "-")}
    if names:
        one = "|".join(sorted(map(re.escape, names), key=len, reverse=True))
        host = re.compile(rf"(?<![\w.-])({one})(?=:\d)|(?<=//)({one})(?=/|$)")

    def follow(v):   # http://<service>:<port> in a setting or command
        if isinstance(v, str) and names:
            return host.sub(lambda m: names[m.group(0)], v)
        if isinstance(v, list):
            return [follow(x) for x in v]
        return {k: follow(x) for k, x in v.items()} if isinstance(v, dict) else v

    def setting(k, v):   # DB_HOST: calc-db; the app's own bare name is its identity unless the setting names a host
        if v in names and (v != old or re.search(r"HOST|ADDR|UPSTREAM|SERVER", str(k).upper())):
            return names[v]
        return follow(v)

    out = {}
    for key, svc in services.items():
        svc = {k: follow(v) if k in ("command", "entrypoint") else v
               for k, v in (svc or {}).items() if k != "container_name"}
        env = svc.get("environment")
        if isinstance(env, dict):
            svc["environment"] = {k: setting(k, v) for k, v in env.items()}
        elif isinstance(env, list):
            pairs = [str(e).partition("=") for e in env]
            svc["environment"] = [f"{k}={setting(k, v)}" if eq else k for k, eq, v in pairs]
        dep = svc.get("depends_on")
        if isinstance(dep, list):
            svc["depends_on"] = [names.get(x, x) for x in dep]
        elif isinstance(dep, dict):
            svc["depends_on"] = {names.get(k, k): v for k, v in dep.items()}
        mode = svc.get("network_mode")
        if isinstance(mode, str) and mode.startswith("service:"):
            svc["network_mode"] = "service:" + names.get(mode[8:], mode[8:])
        out[names.get(key, key)] = svc
    vols = {k: {a: b for a, b in v.items() if a != "name"} if isinstance(v, dict) else v
            for k, v in (compose.get("volumes") or {}).items()}
    return {**compose, "services": out, **({"volumes": vols} if vols else {})}


def as_copy(snap: Path, d: dict, wtext: str, cfg_p: Path, compose: dict, copy: str) -> tuple[dict, str, dict]:
    """(manifest, wizard.md text, compose) of the checked snapshot as the app `copy`; its config.json and skill are
    rewritten in the snapshot. The copy fills no spot and takes over no other app: those stay with the installed one."""
    import yaml
    from . import wizardmd
    old = str(d["id"])
    name = copy_name(str(d.get("name") or old))
    d = {**{k: v for k, v in d.items() if k not in _ONE_ONLY}, "id": copy, "name": name}
    cfg = json.loads(cfg_p.read_text())
    cfg_p.write_text(json.dumps({**cfg, "id": copy, "name": d["name"]}, indent=2) + "\n")
    skill = snap / str(d.get("skill") or "")
    if d.get("skill") and skill.is_file() and skill.resolve().is_relative_to(snap.resolve()):
        head, sep, rest = skill.read_text().partition("\n---\n")   # two skills never share one name
        skill.write_text(re.sub(
            rf"(?m)^name:[ \t]*['\x22]?{re.escape(old)}['\x22]?[ \t]*$", f"name: {copy}", head) + sep + rest)
    text = "---\n" + yaml.safe_dump(d, sort_keys=False, allow_unicode=True) + "---\n\n" + wizardmd.body(wtext) + "\n"
    return d, text, _own_services(compose, old, copy)


# --- previews: an agent build running for one chat, not in the owner's Apps until he saves it -----------------
# Jan, 26 Nov 2026: "temporary is good, I need to be able to save it, but the app stays temporary and attached to the
# chat until I do; the chat lingers around forever". A preview is a real install (same container, data and address as
# the saved app later), marked here with the chat it belongs to. The shell keeps marked apps out of Apps and search and
# shows them beside their chat. Saving removes the mark: nothing moves and the data stays. Nothing expires.
# On for everyone (humanitylabs-org/wizard-ux#2410): every build is previewed; `wam build-link` always says so.
PREVIEWS = "agent-previews.json"
_previews_lock = threading.Lock()


def _previews_path(c) -> Path:
    return Path(getattr(c, "home", None) or Path.home() / ".wizard-os") / PREVIEWS


def previews(c) -> dict:
    """{app id: {"session", "sha256", "at"}} for the previews that still run: the installed copy is that same agent build
    (its `.wizard-source` names the recorded sha256). A marker left by a removed preview never claims a later Store or
    other install of the same id (wizard-ux#2310)."""
    from . import cli
    try:
        data = json.loads(_previews_path(c).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    ids = set(cli.installed_ids(c.runtipi()))
    out = {}
    for k, v in data.items():
        if not (ID.fullmatch(str(k)) and isinstance(v, dict) and k in ids):
            continue
        have = installed(c, k)
        if have and have.get("sha256") == v.get("sha256"):
            out[k] = v
    return out


def drop_preview(c, app_id: str) -> None:
    """Forget a preview's marker (the app was removed, or installed as an ordinary app). Never raises."""
    try:
        with _previews_lock:
            try:
                data = json.loads(_previews_path(c).read_text())
            except (OSError, ValueError):
                return
            if isinstance(data, dict) and app_id in data:
                data.pop(app_id)
                _write_previews(c, data)
    except OSError:
        pass


def _write_previews(c, data: dict) -> None:
    p = _previews_path(c)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{PREVIEWS}.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    tmp.replace(p)


def mark_preview(c, app_id: str, session: str, sha256: str, *, still_marked: bool = False,
                 build: str | None = None) -> bool:
    """Mark the app as a preview of `session`. `still_marked`: only while its marker is still there, so an owner's Save
    made while a preview update ran is never undone when that update finishes (wizard-ux#2310). `build`: what the
    agent called it, recorded as `of` when it runs as a copy under another id (the shell finds its row by it)."""
    with _previews_lock:
        try:
            data = json.loads(_previews_path(c).read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if still_marked and app_id not in data:
            return False
        data[app_id] = {"session": session, "sha256": sha256, "at": int(time.time()),
                        **({"of": build} if build and build != app_id else {})}
        _write_previews(c, data)
    return True


def save_preview(c, app_id: str) -> dict:
    """The owner keeps the preview: it becomes an ordinary app in his Apps (same container, same data)."""
    with _previews_lock:
        try:
            data = json.loads(_previews_path(c).read_text())
        except (OSError, ValueError):
            data = {}
        if app_id not in data:
            raise BuildError("This app isn't a preview (already saved, or never previewed).", 404)
        data.pop(app_id)
        _write_previews(c, data)
    return {"app": app_id, "state": "saved"}


# --- the selection ------------------------------------------------------------------------------------------------

def resolve(c, app_id: str, body: dict) -> dict:
    """The server-side selection for a `build` body (store_selection.resolve hands it here). Operation `preview`
    (with the chat's `session`) is always available."""
    keys = {"source", "build", "sha256", "operation"} | ({"session"} if body.get("operation") == "preview" else set())
    if set(body) != keys:
        raise ValueError("exact source, build, sha256 and operation required; ask your agent for a new link")
    build, sha, operation = body["build"], body["sha256"], body["operation"]
    session = body.get("session", "")
    if not all(isinstance(x, str) for x in (build, sha, operation, session)) or not ID.fullmatch(build) \
            or not SHA256.fullmatch(sha) or operation not in ("install", "update", "preview") \
            or (operation == "preview" and not SESSION.fullmatch(session)):
        raise ValueError("invalid build selection")
    if build != app_id:
        raise ValueError("the build and the app id differ")
    return {"source": "build", "build": build, "sha256": sha, "operation": operation,
            **({"session": session} if operation == "preview" else {}),
            # what store_install.start compares a second tap against
            "repo": f"local/{build}", "commit": commit_of(sha)}


def current(c, selection: dict) -> bool:
    """An update to exactly the build that is installed: nothing to do (`already current`)."""
    from . import cli
    ids = cli.installed_ids(c.runtipi())
    app_id = target_of(c, selection["build"], ids)
    have = installed(c, app_id)
    if selection["operation"] == "preview":   # only this chat's own running preview of exactly this build (wizard-ux#2310):
        pv = previews(c).get(app_id)   # a saved app is refused and another chat's preview moves, in execute()
        if not pv or pv.get("session") != selection.get("session"):
            return False
    return bool(selection["operation"] in ("update", "preview") and have and have.get("sha256") == selection["sha256"]
                and app_id in ids)


def precheck(c, selection: dict) -> None:
    """Refuse at once (BuildError) what prepare would refuse: no such build, changed since the link, a failed check."""
    _, folder = find(c, selection["build"])
    with tempfile.TemporaryDirectory(prefix=".agent-build-") as tmp:
        snap, digest = snapshot(folder, Path(tmp))
        if digest != selection["sha256"]:
            raise BuildError(CHANGED, 409)
        problems = check(snap, selection["build"])[4]
    if problems:
        raise BuildError("Not installed: " + "; ".join(problems)[:600], 422)


_prepare_lock = threading.Lock()


def prepare(c, selection: dict, app_id: str | None = None) -> dict:
    """Find, snapshot, check and write the build into the Wizard store folder, as `app_id` (target_of; default its own
    id). Returns the install record."""
    from . import cli, packaging, private, stock_recipe, stock_runtipi
    build, sha = selection["build"], selection["sha256"]
    app_id = app_id or build
    agent, folder = find(c, build)
    with _prepare_lock, tempfile.TemporaryDirectory(prefix=".agent-build-") as tmp:
        snap, digest = snapshot(folder, Path(tmp))
        if digest != sha:
            raise BuildError(CHANGED, 409)
        d, wtext, cfg_p, compose, problems = check(snap, build)
        if problems:
            raise BuildError("Not installed: " + "; ".join(problems)[:600], 422)
        bad = _pullable(compose)
        if bad:
            raise BuildError("Not installed: these images can't be downloaded without a login: " + ", ".join(bad), 422)
        if app_id != build:
            d, wtext, compose = as_copy(snap, d, wtext, cfg_p, compose, app_id)
        commit = commit_of(sha)
        root = Path(c.runtipi_root)
        try:
            from .mirrors import resolve_images
            resolve_images(compose)
            rt = d.get("runtime") or {}
            target = packaging.source_dir(packaging.app_data_root(root), cli.STORE, app_id, commit)
            packaging.prepare_package(rt.get("package"), compose, snap, target, app_id, commit)
        except packaging.PackagingError as e:
            raise BuildError(f"Not installed: {e}", 422) from None
        source_doc = {"source": SOURCE, "agent": agent, "sha256": sha, "repo": f"local/{app_id}", "local": True,
                      **({"copy_of": build} if app_id != build else {})}
        src_url = str(d.get("source") or "")
        try:
            private.write_recipe(root, cli.STORE, snap, d, wtext, cfg_p, compose, commit,
                                 source_url=src_url if src_url.startswith("https://") else "https://aiwizards.com/",
                                 source_doc=source_doc, selection={"repo": f"local/{app_id}", "commit": commit},
                                 stock=stock_runtipi.on(c.home))
        except stock_recipe.StockRecipeError as e:
            raise BuildError(f"Not installed: {e}", 422) from None
    return {"id": app_id, "repo": f"local/{app_id}", "uses": d.get("uses") or [], "private": True,
            "install": {"commit": commit}, "agent": agent}


def execute(c, build: str, selection: dict) -> dict:
    """Install or update the build (store_install.start runs this in its job thread), under its own id or as a copy
    beside the Store's app of that id (target_of)."""
    from . import app_updates, cli, recipe_dir
    ids = cli.installed_ids(c.runtipi())
    app_id = target_of(c, build, ids)
    operation = selection["operation"]
    if operation == "preview":
        if app_id in ids and app_id not in previews(c):
            raise ValueError("this app is already in your Apps; ask your agent for a new link to update it")
        was_preview = app_id in ids
        result = execute(c, build, {**selection, "operation": "update" if was_preview else "install"})
        if app_id in cli.installed_ids(c.runtipi()) and not (isinstance(result, dict) and result.get("error")):
            mark_preview(c, app_id, selection["session"], selection["sha256"], still_marked=was_preview, build=build)
        return result
    if operation == "install" and app_id in ids:
        raise ValueError("already installed; ask your agent for a new link to update it")
    if operation == "update":
        if app_id not in ids and app_id == build:
            raise ValueError("not installed; ask your agent for a new link to install it")
        if installed(c, app_id) is None:
            raise ValueError("this app came from the Store, not from your agent; nothing changed")
        if current(c, selection):
            return {"status": "running", "note": CURRENT}
    folder = Path(c.runtipi_root) / "repos" / cli.STORE / "apps" / app_id
    before = recipe_dir.keep(folder)   # stock Runtipi holds the store's recipe here also when it is not installed
    try:
        record = prepare(c, selection, app_id)
    except BaseException:
        recipe_dir.put_back(folder, before)
        raise
    if operation == "install":
        try:
            with recipe_dir.held(c.home, folder):   # #2013
                result = cli.install(c, app_id, _record=record)
        except BaseException:
            try:
                gone = app_id not in cli.installed_ids(c.runtipi())
            except Exception as e:  # noqa: BLE001 - no answer must not replace the install's own error (#1987)
                print(f"WARNING: Runtipi did not say whether {app_id} is installed: {str(e)[:160]}", file=sys.stderr)
                gone = False
            if gone:   # nothing installed: leave no recipe of ours behind
                if before is None:
                    recipe_dir.remove(folder)
                recipe_dir.put_back(folder, before)
            raise
        drop_preview(c, app_id)   # an ordinary install: a removed preview's old marker never claims it
        recipe_dir.forget(before)
        return result
    # an app update: the installed data stays; a failed check rolls back from the update's own backup
    try:   # #1655: new required settings filled like the hourly run; owner-only ones refuse it, nothing changed
        with recipe_dir.held(c.home, folder):
            result = app_updates.store_update(c, app_id, lambda: cli.app_update(
                c, app_id, settings=app_updates.settings_step(c, app_id)))
    except SystemExit:
        recipe_dir.put_back(folder, before)
        raise
    cli.write_registry(c)
    if result.get("error"):
        recipe_dir.put_back(folder, before)   # the store recipe follows the version that runs again
    else:
        recipe_dir.forget(before)
    return result


# --- what `wam build-link` reads inside the agent --------------------------------------------------------------

def shell_origin(c) -> str:
    """The shell's own https origin (the one Tailscale Serve maps the Store route on), or '' when unknown."""
    from . import store_install as si
    try:
        lp = Path(c.home) / "links.json"
        host = (json.loads(lp.read_text()) if lp.is_file() else {}).get("host")
        got = sorted(si.served_origins(host)) if host else []
    except (OSError, ValueError):
        got = []
    got = got or sorted(si.gateway_origins(c.home))
    return got[0] if got else ""


def sync_markers(c) -> list[str]:
    """Write `dev/.install-agent-builds.json` (`on` stays for agent bundles from before the switch was removed) in every agent's dev folder, so the agent's `wam build-link` knows which
    origin to print; `previews` is always true now the owner's switch is on for everyone (humanitylabs-org/wizard-ux#2410).
    Returns the folders changed. A forged marker only changes the wording or origin of a link the Store route still
    checks."""
    from . import agent_files
    body = json.dumps({"on": True, "origin": shell_origin(c), "previews": True}) + "\n"
    changed = [str(base) for _, base, _ in host_dev_folders(c, create=True) if _write_marker(base, body)]
    for agent in agents(c):
        data = _data_folder(c, agent)
        try:
            if data and _marker_due(data, body):
                done = agent_files.do(data, "write_marker", body=body)
                _told[data] = (body, time.monotonic())
                changed += [str(data / name) for name in done["changed"]]
        except (OSError, ValueError):
            continue
    return changed


_told: dict[Path, tuple[str, float]] = {}   # agent's data folder -> the marker last written through its container
MARKER_AGAIN = 600.0


def _marker_due(data: Path, body: str) -> bool:
    """Another account's folder takes a step in its container each time: only while that runs, and not every minute."""
    from . import agent_files
    if not agent_files.foreign(data):
        return True
    said, at = _told.get(data, ("", 0.0))
    return (said != body or time.monotonic() - at > MARKER_AGAIN) and agent_files.running(data)


def start_watch(c, every: float = 60.0) -> None:
    """`wam serve`: keep the agents' markers in step with the shell origin (links.json can change)."""
    def loop():
        while True:
            try:
                sync_markers(c)
            except Exception:  # noqa: BLE001 - never takes the API down
                pass
            time.sleep(every)
    threading.Thread(target=loop, name="agent-builds-markers", daemon=True).start()
