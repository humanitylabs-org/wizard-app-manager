"""App renames: an app's id follows its name, and an installed app moves to its new id without losing anything.

An app is renamed by its publisher: the new release changes `id:` and lists the old id(s) in wizard.md
`renamed_from: [old-id]`. The index then offers the app under the new id. `migrate()` moves an installed old-id app
to that id on this box:

  1. stop the old app and park its Runtipi port on a free one, so the new install can take the same port
  2. copy its data (app-data) and owner overrides (user-config: app.env, compose override) to the new id
  3. carry the owner's connection decisions (wizard-grants.json, as consumer and as provider), its gateway route
     (<wizard-os home>/routes.json, incl. staged_as), Connection Router routes and update holds
  4. install the new id with the old app's saved settings (same port, same flags, same env values)
  5. verify the new app: containers up, its health URL / MCP endpoint answers, the data copy is complete
  6. only then: keep the old data as `<old>.old-<date>` and uninstall the old app

Any failure before step 6 rolls everything back (the new app is uninstalled, every touched file restored, the old
app gets its port back and is started again). Nothing is moved-and-deleted: the old data stays on disk.

Every file under the Runtipi root is touched through the `runtipi` container (root), because Runtipi owns them.
"""
from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RUNTIPI_CONTAINER = "runtipi"
LOCK = "app-rename.lock"
CARRY_STATE_FILES = ("app-updates.json",)   # <wizard-os home> files keyed by app id that move with the app


# ---------------------------------------------------------------- naming rule (also used by app_standard)

def kebab(name: str) -> str:
    """The id an app name stands for: lowercase words joined by hyphens ("Connected accounts" -> connected-accounts)."""
    return re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")


def id_matches_name(app_id: str, name: str) -> bool:
    """An app id must be its name in kebab-case, optionally with the `wizard-` prefix (wizard-calendar = Calendar)."""
    k = kebab(name)
    return bool(k) and app_id in (k, f"wizard-{k}")


def renamed_from(w: dict) -> list[str]:
    """The validated `renamed_from` ids of a wizard.md front matter (a string or a list), never the app's own id."""
    v = (w or {}).get("renamed_from")
    v = [v] if isinstance(v, str) else v if isinstance(v, list) else []
    # Strings first: a malformed entry (a mapping, a nested list) is unhashable and must drop out, never raise.
    return [x for x in dict.fromkeys(x for x in v if isinstance(x, str)) if ID.fullmatch(x) and x != (w or {}).get("id")]


# ---------------------------------------------------------------- root-owned files through the runtipi container

def _sh(script: str, *args: str, stdin: bytes | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    from .agent_link import _docker
    return subprocess.run(_docker() + ["exec", "-i", RUNTIPI_CONTAINER, "sh", "-c", script, "_", *args],
                          input=stdin, capture_output=True, timeout=timeout)


def _ok(p: subprocess.CompletedProcess, what: str) -> subprocess.CompletedProcess:
    if p.returncode:
        raise RuntimeError(f"{what}: {(p.stderr or p.stdout or b'').decode(errors='replace').strip()[:200]}")
    return p


def rt_read(path: str) -> bytes | None:
    """A file under /data in the runtipi container, or None when it does not exist."""
    p = _sh('[ -f "$1" ] || exit 3; cat "$1"', path)
    if p.returncode == 3:
        return None
    return _ok(p, f"read {path}").stdout


def rt_write(path: str, data: bytes, mode: str | None = None) -> None:
    """Replace a file atomically (keeps the existing file's mode unless `mode` is given)."""
    _ok(_sh('d=$(dirname "$1"); mkdir -p "$d"; t="$1.wam-rename.$$"; cat > "$t" || exit 1; '
            'if [ -n "$2" ]; then chmod "$2" "$t"; elif [ -f "$1" ]; then chmod "$(stat -c %a "$1")" "$t"; fi; '
            'mv -f "$t" "$1"', path, mode or "", stdin=data), f"write {path}")


def rt_exists(path: str) -> bool:
    return _sh('[ -e "$1" ]', path).returncode == 0


def rt_nonempty_dir(path: str) -> bool:
    return _sh('[ -d "$1" ] && [ -n "$(ls -A "$1")" ]', path).returncode == 0


def rt_copy_tree(src: str, dst: str) -> None:
    """cp -a src dst (dst must not exist), built beside dst and renamed into place only when complete."""
    _ok(_sh('[ ! -e "$2" ] || { echo "$2 already exists"; exit 1; }; t="$2.wam-rename-copy"; rm -rf "$t"; '
            'cp -a "$1" "$t" && mv "$t" "$2" || { rm -rf "$t"; exit 1; }', src, dst), f"copy {src} -> {dst}")


def rt_move(src: str, dst: str) -> None:
    _ok(_sh('[ ! -e "$2" ] || { echo "$2 already exists"; exit 1; }; mv "$1" "$2"', src, dst), f"move {src} -> {dst}")


def _mount_destination() -> str | None:
    """Where the runtipi container mounts Runtipi's app-data, from its own mounts (`docker inspect`), or None."""
    from .agent_link import _docker
    try:
        p = subprocess.run(_docker() + ["inspect", RUNTIPI_CONTAINER, "--format", "{{json .Mounts}}"],
                           capture_output=True, timeout=30)
        mounts = json.loads(p.stdout or b"null") if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    dests = sorted({str(m.get("Destination") or "").rstrip("/") for m in mounts or [] if isinstance(m, dict)})
    hits = [d for d in dests if d.rsplit("/", 1)[-1] == "app-data"]
    return min(hits, key=len) if hits else None


_APP_DATA: list[str] = []


def app_data_dir() -> str:
    """Runtipi's app-data folder inside the runtipi container (#869). Runtipi 4 mounts it on its own at `/app-data`
    (`${RUNTIPI_APP_DATA_PATH}/app-data:/app-data`), not under `/data` like state/ or user-config/: read the
    container's mounts, else look for the folder. Raises when neither is there, so a move never copies from a
    folder that does not exist and calls it done."""
    if _APP_DATA:
        return _APP_DATA[0]
    found = _mount_destination()
    if not found:
        p = _sh('for d in /app-data /data/app-data; do [ -d "$d" ] && { echo "$d"; exit 0; }; done; exit 3')
        found = p.stdout.decode().strip() if p.returncode == 0 else None
    if not found:
        raise RenameError("cannot find Runtipi's app-data folder inside the runtipi container")
    _APP_DATA.append(found)
    return found


def rt_files(path: str) -> set[str]:
    """The relative paths of the files in a tree (empty when it does not exist)."""
    p = _sh('[ -d "$1" ] || exit 0; cd "$1" && find . -type f', path)
    return {x[2:] if x.startswith("./") else x for x in _ok(p, f"list {path}").stdout.decode().splitlines() if x}


def rt_tree_summary(path: str) -> dict:
    """{files, bytes} of a tree (for the copy check)."""
    p = _sh('[ -d "$1" ] || { echo "0 0"; exit 0; }; '
            'echo "$(find "$1" -type f | wc -l) $(find "$1" -type f -exec cat {} + 2>/dev/null | wc -c)"', path)
    files, size = (_ok(p, f"summarise {path}").stdout.decode().split() + ["0", "0"])[:2]
    return {"files": int(files), "bytes": int(size)}


# ---------------------------------------------------------------- id rewriting in owner state

def rename_in_grants(doc: dict, old: str, new: str) -> dict:
    """The App Manager's wizard-grants.json with every reference to `old` (consumer, provider, sensitive, Layer 2
    bookkeeping, notices) pointing at `new`. Slots (`slot:...`) and other apps are untouched."""
    def one(x):
        return new if x == old else x

    out = json.loads(json.dumps(doc))
    for key in ("grants", "denied", "pending", "notices"):
        for g in out.get(key) or []:
            if isinstance(g, dict):
                for f in ("from", "to"):
                    if g.get(f) == old:
                        g[f] = new
    for key in ("sensitive", "layer2_removing", "seeded"):
        if isinstance(out.get(key), list):
            out[key] = list(dict.fromkeys(one(x) if isinstance(x, str) else x for x in out[key]))
    l2 = out.get("layer2")
    if isinstance(l2, dict):
        for key in ("managed", "endpoints"):
            m = l2.get(key)
            if isinstance(m, dict):
                l2[key] = {one(k): (list(dict.fromkeys(one(x) for x in v)) if isinstance(v, list)
                                    else {one(kk): vv for kk, vv in v.items()} if isinstance(v, dict) else v)
                           for k, v in m.items()}
        if isinstance(l2.get("adopted"), list):
            l2["adopted"] = list(dict.fromkeys(one(x) for x in l2["adopted"]))
    return out


def rename_in_routes(doc: dict, old: str, new: str) -> dict:
    """<wizard-os home>/routes.json: the app's entry moves to the new id; a staging label that carries the old id
    (cinequeue-next) carries the new one (movies-next).

    The gateway path (`view`) stays exactly as it is (#1053). It is the path the box's gateway already serves the
    app at, and the moved app keeps the old app's port, so that route keeps reaching it; the App Manager creates no
    gateway routes, so a new path would point the tile at nothing. Above all a release's wizard.md `view.path` is a
    path inside the app (`/` for Finances), never a gateway path: using it made Finances' tile open the gateway root."""
    out = {}
    for k, v in (doc or {}).items():
        if k == old and isinstance(v, dict):
            v = dict(v)
            st = v.get("staged_as")
            if isinstance(st, str) and (st == old or st.startswith(old + "-")):
                v["staged_as"] = new + st[len(old):]
            k = new
        out[k] = v
    return out


def rename_in_router(doc: dict, old: str, new: str) -> dict:
    """Connection Router routes.json: `<app>/<feature>` routes and `<app>/<service>` services of `old`."""
    out = json.loads(json.dumps(doc))
    routes = out.get("routes")
    if isinstance(routes, dict):
        nr = {}
        for k, v in routes.items():
            app, sep, feat = k.partition("/")
            if app == old:
                k = f"{new}{sep}{feat}"
                if isinstance(v, dict) and v.get("app") == old:
                    v["app"] = new
            if isinstance(v, dict) and v.get("provider") == old:
                v["provider"] = new
            nr[k] = v
        out["routes"] = nr
    services = out.get("services")
    if isinstance(services, dict):
        out["services"] = {(new + k[len(old):] if k.startswith(old + "/") else k): (new if v == old else v)
                           for k, v in services.items()}
    if isinstance(out.get("provider_order"), list):
        out["provider_order"] = [new if x == old else x for x in out["provider_order"]]
    return out


def rename_in_updates_state(doc: dict, old: str, new: str) -> dict:
    out = dict(doc or {})
    if isinstance(out.get("holds"), list):
        out["holds"] = sorted({new if x == old else x for x in out["holds"]})
    if isinstance(out.get("failed"), dict):
        out["failed"] = {(new if k == old else k): v for k, v in out["failed"].items() if k != old}
    return out


OWNER_UI_FILES = ("launcher.json", "workspaces.json")   # <wizard-os home> shell state that names apps by id


def rename_in_owner_ui(doc, old: str, new: str):
    """Shell state (open desks' windows `appId`, launcher `in_development`): exact references to `old` become `new`.
    Window urls stay; the gateway redirects an old app path to the new one."""
    if isinstance(doc, dict):
        out = {}
        for k, v in doc.items():
            if k in ("appId", "app_id") and v == old:
                v = new
            elif k == "in_development" and isinstance(v, list):
                v = list(dict.fromkeys(new if x == old else x for x in v))
            else:
                v = rename_in_owner_ui(v, old, new)
            out[k] = v
        return out
    if isinstance(doc, list):
        return [rename_in_owner_ui(x, old, new) for x in doc]
    return doc


def rename_compose_override(text: str, old: str, new: str, services: set[str]) -> str:
    """The owner's user-config compose override: a service block named after the old id is renamed when the new
    recipe's service is named after the new id, and so is its name in wam's x-wizard-networks record (so `wam network
    reconcile` still finds what it wrote). Line-based: overrides use compose tags (!reset, !override) that a plain
    YAML loader refuses. Aliases (wizard-connectors-calendar), other services and every value stay as they are."""
    if new not in services:
        return text
    word = re.compile(rf"(?<![\w-]){re.escape(old)}(?![\w-])")
    out, block = [], None
    for line in text.splitlines(keepends=True):
        top = re.match(r"^([A-Za-z0-9_.-]+):", line)
        if top:
            block = top.group(1)
        if block == "services" and re.match(rf"^(\s+){re.escape(old)}:\s*(#.*)?$", line):
            line = re.sub(rf"^(\s+){re.escape(old)}:", rf"\g<1>{new}:", line)
        elif block == "x-wizard-networks" and not top:
            line = word.sub(new, line)
        out.append(line)
    return "".join(out)


def drop_image_pins(text: str) -> str:
    """A staging copy's override may pin the branch build (`image:` / `build:` under a service). Moving to the
    released app drops just those keys, so the released recipe's image runs; every other owner value stays."""
    out, block, svc_indent, skip_deeper = [], None, None, None
    for line in text.splitlines(keepends=True):
        top = re.match(r"^([A-Za-z0-9_.-]+):", line)
        if top:
            block, svc_indent, skip_deeper = top.group(1), None, None
            out.append(line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if skip_deeper is not None:
            if not line.strip() or indent > skip_deeper:
                continue
            skip_deeper = None
        if block == "services" and line.strip() and not line.lstrip().startswith("#"):
            if svc_indent is None or indent <= svc_indent:
                svc_indent = indent          # a service name line
            elif re.match(r"^\s+(image|build)\s*:", line):
                skip_deeper = indent         # drop the key and its nested lines
                continue
        out.append(line)
    return "".join(out)


# ---------------------------------------------------------------- agent access to the app (Agent Service, #58/#60)

def _rename_list(v, old: str, new: str):
    return list(dict.fromkeys(new if x == old else x for x in v)) if isinstance(v, list) else v


def rename_in_agent(doc: dict, old: str, new: str) -> dict:
    """An agent's app ticks (agents/<id>/agent.json `permissions`, or `.main-agent.json` at top level) follow the app,
    so an agent keeps exactly the access the owner gave it: no tick is lost, and none is added."""
    out = json.loads(json.dumps(doc))
    target = out.get("permissions") if isinstance(out.get("permissions"), dict) else out
    for key in ("wizard_apps", "agent_apps"):
        if key in target:
            target[key] = _rename_list(target[key], old, new)
    return out


def rename_in_apps_seen(doc: dict, old: str, new: str) -> dict:
    """agents/.apps-seen.json: the new id was already offered (as the old one). Without this the Agent Service treats
    it as a brand-new app and ticks it for the main agent (and, if private, every private agent), even where the
    owner had unticked the old id. The old id stays listed too, so neither id ever reads as fresh mid-move."""
    out = json.loads(json.dumps(doc))
    for key in ("apps", "private"):
        v = out.get(key)
        if isinstance(v, list) and old in v and new not in v:
            out[key] = sorted([*v, new])
    return out


def rename_in_bindings(doc: dict, old: str, new: str) -> dict:
    """app-bindings.json (#60): which agent the app sends its work to."""
    out = json.loads(json.dumps(doc))
    apps = out.get("apps")
    if isinstance(apps, dict) and old in apps and new not in apps:
        out["apps"] = {(new if k == old else k): v for k, v in apps.items()}
    return out


def rename_in_gateway_keys(doc: dict, old: str, new: str) -> dict:
    """grants/agent-service.json (spec/PERMISSIONS.md): the gateway's grant key for the app follows its id."""
    out = json.loads(json.dumps(doc))
    og = out.get("outgoing")
    if isinstance(og, dict) and old in og and new not in og:
        out["outgoing"] = {(new if k == old else k): v for k, v in og.items()}
    return out


def _agent_state_files(c) -> dict:
    """{key: (path, rewrite)} of Agent Service state that names apps by id. A path under the Runtipi root is written
    through the runtipi container (as `/data/...`); anything else is a plain file of the owner."""
    from . import kinds
    out: dict = {}
    root = kinds.agents_dir(Path(c.home), Path(c.runtipi_root))
    if root:
        try:
            names = sorted(d.name for d in root.iterdir() if d.is_dir() and ID.fullmatch(d.name))
        except OSError:
            names = []
        for n in names:
            out[f"agent:{n}"] = (root / n / "agent.json", rename_in_agent)
        out["agents:main"] = (root / ".main-agent.json", rename_in_agent)
        out["agents:seen"] = (root / ".apps-seen.json", rename_in_apps_seen)
        out["agents:bindings"] = (root.parent / "app-bindings.json", rename_in_bindings)
    out["gateway-keys"] = (Path(c.home) / "grants" / "agent-service.json", rename_in_gateway_keys)
    return out


def _under_runtipi(c, path: Path) -> str | None:
    """The path inside the runtipi container of a host file under the Runtipi root: app-data/... is Runtipi's own
    app-data mount (#869), every other root folder sits under /data."""
    from . import packaging
    for base, inner in ((packaging.app_data_root(Path(c.runtipi_root)), None),
                        (Path(c.runtipi_root), "/data")):
        try:
            rel = Path(path).relative_to(base)
        except ValueError:
            continue
        inner = inner or app_data_dir()
        return inner + ("/" + rel.as_posix() if rel.parts else "")
    return None


def _host_data(c, app_id: str) -> bool:
    """Whether the host's app-data folder of `app_id` exists with something in it (an unreadable one counts as data):
    the check that a move which copied nothing really had nothing to copy (#869)."""
    from . import cli, packaging
    d = packaging.app_data_root(Path(c.runtipi_root)) / cli.STORE / app_id
    try:
        if not d.is_dir():
            return False
    except OSError:
        return True
    try:
        return any(True for _ in d.iterdir())
    except OSError:
        return True


def _fread(c, path: Path) -> bytes | None:
    inner = _under_runtipi(c, path)
    if inner:
        return rt_read(inner)
    try:
        return Path(path).read_bytes() if Path(path).is_file() else None
    except OSError as e:
        raise RenameError(f"cannot read {path}: {e}") from e


def _fwrite(c, path: Path, data: bytes) -> None:
    inner = _under_runtipi(c, path)
    if inner:
        rt_write(inner, data)
        return
    p = Path(path)
    t = p.with_name(p.name + ".wam-rename")
    t.write_bytes(data)
    try:
        t.chmod(p.stat().st_mode & 0o777)
    except OSError:
        t.chmod(0o600)
    t.replace(p)


# ---------------------------------------------------------------- finding renames the index offers

def _source(runtipi_root: Path, store: str, app_id: str) -> dict:
    try:
        return json.loads((Path(runtipi_root) / "apps" / store / app_id / ".wizard-source").read_text())
    except (OSError, ValueError):
        return {}


# A staging copy's id: the released id plus its label (search-preview, movies-next, agent-philosopher); see
# app_standard.id_rows. Only these ids are looked up by name when their own source offers no update.
STAGING_ID = re.compile(r"^(?:(?P<pre>agent|demo|test|preview)-)?(?P<base>[a-z0-9][a-z0-9-]*?)"
                        r"(?:-(?P<label>preview|next|test|beta|alpha|agent|demo))?$")


def staging_targets(app_id: str) -> list[str]:
    """The released ids a staging copy stands for: search-preview -> [search, wizard-search]. [] for a plain id."""
    m = STAGING_ID.fullmatch(app_id or "")
    if not m or not (m.group("pre") or m.group("label")) or not m.group("base"):
        return []
    base = m.group("base")
    return [base] if base.startswith("wizard-") else [base, f"wizard-{base}"]


def _claimed_by_release(c, old: str, have: set, fetch, search) -> dict | None:
    """A staging copy (installed from a branch, a local build or a private test pin, wizard-os#628) has no update
    of its own. When the released app of the same name claims it (its wizard.md lists the staging id in
    `renamed_from`), the copy moves to that app like any rename, keeping its data, settings and connections.
    Nothing moves without that explicit claim by the publisher."""
    for new in staging_targets(old):
        if new == old or new in have:
            continue
        try:
            hits = search(new)
        except Exception:  # noqa: BLE001 - the index being down never blocks updates
            continue
        for h in hits or []:
            repo = h.get("repo")
            if h.get("id") != new or not isinstance(repo, str) or "/" not in repo:
                continue
            try:
                rec = fetch(repo)
            except Exception:  # noqa: BLE001
                continue
            if rec.get("id") == new and rec.get("listed", True) and old in renamed_from(rec.get("manifest") or {}):
                return {"from": old, "to": new, "repo": rec.get("repo") or repo, "name": rec.get("name") or new,
                        "staging": True}
    return None


def _installed_wizard_md(c, app_id: str) -> dict:
    """The wizard.md of the installed copy (apps/<store>/<id>), never the store's newer recipe."""
    from . import cli, registry
    f = Path(c.runtipi_root) / "apps" / cli.STORE / app_id / "wizard.md"
    try:
        return registry._front(f.read_text()) if f.is_file() else {}
    except (OSError, ValueError):
        return {}


def _move_dirs(c, old: str, new: str) -> list[Path]:
    """The backup folders of earlier moves of `old` to `new` (<wizard-os home>/renames/<old>-to-<new>-<ts>), newest
    first, that did not end rolled back: proof this box already copied the old app's data to the new id."""
    out = []
    for d in sorted((Path(c.home) / "renames").glob(f"{old}-to-{new}-*"), reverse=True):
        if not (d / "app.json").is_file():
            continue
        try:
            res = json.loads((d / "result.json").read_text()) if (d / "result.json").is_file() else None
        except (OSError, ValueError):
            continue
        if res is None or res.get("renamed") is True:   # interrupted after the copy, or done but the old app stayed
            out.append(d)
    return out


def _half_done(c, old: str, status: dict) -> dict | None:
    """A move that installed the new id but left the old app installed and stopped (#832: its uninstall failed or
    the run was cut off). The new app's installed wizard.md claims the old id and this box's own move record shows the
    data was copied, so finishing it only retires the old app (its data is kept as <old>.old-<date>)."""
    if status.get(old) != "stopped":
        return None   # the owner started the old app again: leave both alone
    for new in sorted(k for k in status if k and k != old):
        if status.get(new) not in ("running", "stopped"):
            continue
        w = _installed_wizard_md(c, new)
        if old in renamed_from(w) and _move_dirs(c, old, new):
            from . import cli
            return {"from": old, "to": new, "repo": _source(c.runtipi_root, cli.STORE, new).get("repo"),
                    "name": w.get("name") or new, "finish": True}
    return None


def due(c, rt=None, installed: list[dict] | None = None, fetch=None, *, nightly: bool = False,
        search=None, only: list[str] | None = None, wait: bool = False) -> list[dict]:
    """Installed apps whose source now publishes them under a new id that names this one in `renamed_from`.
    Public-index apps are checked through their recorded repo's index record (GitHub keeps the old repo name
    redirecting after a repo rename, and the index re-reads it). Private sources are moved with `wam app-rename`.
    `nightly`: the unattended run leaves alone what the nightly updates leave alone (an app the owner holds, a
    system app that moves with the WizardOS release, an exact owner-pinned selection); a rename installs the new
    id's current release, so it is an update too. `wam app-rename <old>` still moves any of them on request.
    `wait` (the hourly timer, #1215): an app the owner is using, or updated within the hour, moves on a later run."""
    from . import app_updates, cli, index
    rt = rt or c.runtipi()
    rows = installed if installed is not None else rt.installed()
    have = {(r.get("app") or {}).get("appName") for r in rows
            if (r.get("app") or {}).get("appStoreSlug") == cli.STORE}
    status = {(r.get("app") or {}).get("appName"): (r.get("app") or {}).get("status") for r in rows
              if (r.get("app") or {}).get("appStoreSlug") == cli.STORE}
    fetch = fetch or (lambda repo: index._get(f"{c.index}/v1/apps/{repo}"))
    search = search or (lambda app_id: index.search(c.index, id=app_id))
    out = []
    skip: set = set()
    if nightly:
        skip = set(app_updates.holds(c.home)) | set(app_updates.SYSTEM_APPS) | set(app_updates._release_managed())
    for old in sorted(x for x in have if x):
        if only is not None and old not in only:
            continue
        if old in skip or (nightly and app_updates._selection_pinned(c.runtipi_root, cli.STORE, old)):
            continue
        if wait and app_updates.wait_reason(c.home, old):
            continue
        finish = _half_done(c, old, status)
        if finish:
            out.append(finish)
            continue
        src = _source(c.runtipi_root, cli.STORE, old)
        repo = src.get("repo")
        rec = None
        if isinstance(repo, str) and not src.get("private") and not src.get("local") and "/" in repo:
            try:
                rec = fetch(repo)
            except Exception:  # noqa: BLE001 - the index being down never blocks updates
                rec = None
        if rec is not None and rec.get("id") == old and rec.get("listed", True):
            continue   # its own source still publishes it under this id: it updates normally
        new = (rec or {}).get("id")
        if (isinstance(new, str) and new != old and new not in have and rec.get("listed", True)
                and old in renamed_from(rec.get("manifest") or {})):
            out.append({"from": old, "to": new, "repo": rec.get("repo") or repo, "name": rec.get("name") or new})
            continue
        claimed = _claimed_by_release(c, old, have, fetch, search)
        if claimed:
            out.append(claimed)
    return out


# ---------------------------------------------------------------- the move

class RenameError(RuntimeError):
    pass


def _paths(store: str, app_id: str) -> dict:
    return {"data": f"{app_data_dir()}/{store}/{app_id}", "user": f"/data/user-config/{store}/{app_id}"}


def _new_record(c, old: str, new: str, repo: str | None = None) -> dict:
    """The new id's install record, from the same source the old app came from, or from `repo` when the app moved
    to its own repo (e.g. a package that lived in a folder of a bigger repo)."""
    from . import cli, private, stock_runtipi
    shape = stock_runtipi.recipe_args(getattr(c, "home", None))
    if repo:
        from . import index
        try:
            rec = index.resolve(c.index, repo)
        except (index.IndexError_, OSError, ValueError):
            rec = None
        if rec and rec.get("id") == new:
            return rec
        return private.prepare(c.runtipi_root, cli.STORE, repo, expected_id=new, **shape)
    src = _source(c.runtipi_root, cli.STORE, old)
    if (src.get("private") or src.get("local")) and isinstance(src.get("repo"), str):
        from . import test_catalog
        if not test_catalog.resolve(new) and new not in c.private_apps:
            return private.prepare(c.runtipi_root, cli.STORE, src["repo"], expected_id=new, **shape)
    src_repo = src.get("repo")
    repo = src_repo if isinstance(src_repo, str) and "/" in src_repo else None
    if repo and not src.get("private") and not src.get("local"):
        from . import index
        try:
            rec = index.resolve(c.index, repo)   # the same source the old app came from, never a namesake
        except (index.IndexError_, OSError, ValueError):
            rec = None
        if rec and rec.get("id") == new:
            # The publisher usually renames the repo too (GitHub redirects the old name), so the index may list the
            # same commit under both names; record the current name.
            sha = (rec.get("install") or {}).get("commit")
            for h in (index.search(c.index, id=new) if sha else []):
                if h.get("repo") in (None, rec.get("repo")):
                    continue
                try:
                    other = index.resolve(c.index, h["repo"])
                except (index.IndexError_, OSError, ValueError):
                    continue
                if (other.get("install") or {}).get("commit") == sha and other.get("id") == new:
                    return other
            return rec
    return cli.resolve_any(c, new)


def _wizard_md(c, new: str) -> dict:
    from . import cli, registry
    for d in (Path(c.runtipi_root) / "repos" / cli.STORE / "apps" / new, Path(c.runtipi_root) / "apps" / cli.STORE / new):
        if (d / "wizard.md").is_file():
            return registry._front((d / "wizard.md").read_text())
    return {}


def _record_source(c, new: str, rec: dict) -> None:
    """The store fetches an index app by id and records the first repo the index names; when the publisher renamed
    the repo, record the current name we resolved (same commit), so updates follow the repo, not its redirect."""
    from . import cli
    repo = rec.get("repo")
    git = (rec.get("install") or {}).get("git")
    if not (isinstance(repo, str) and isinstance(git, str) and git.endswith("/" + repo)):
        return
    for d in (f"/data/apps/{cli.STORE}/{new}", f"/data/repos/{cli.STORE}/apps/{new}"):
        raw = rt_read(d + "/.wizard-source")
        try:
            src = json.loads(raw) if raw else None
        except ValueError:
            continue
        if not isinstance(src, dict) or src.get("source") != "standard" or src.get("private") or src.get("repo") == repo:
            continue
        src.update(repo=repo, git=git)
        rt_write(d + "/.wizard-source", (json.dumps(src, separators=(",", ":")) + "\n").encode())


def _recipe_services(c, new: str) -> set[str]:
    import yaml
    d = Path(c.runtipi_root) / "repos" / "wizardapps" / "apps" / new
    for name in ("docker-compose.yml", "docker-compose.yaml"):
        try:
            doc = yaml.safe_load((d / name).read_text()) or {}
            return set((doc.get("services") or {}).keys())
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            continue
    try:
        doc = json.loads((d / "docker-compose.json").read_text())
        return {str(s.get("name")) for s in doc.get("services") or [] if isinstance(s, dict) and s.get("name")}
    except (OSError, ValueError):
        return set()


def _verify(c, rt, new: str, want_status: str, *, settle: float, probe_seconds: float, sleep=time.sleep) -> str | None:
    from . import app_updates, cli
    urn = f"{new}:{cli.STORE}"
    status = rt.wait_status(urn, {"running", "stopped", "missing", "install_error", "start_error"}, 900)
    if status != want_status:
        return f"the new app is {status} (the old one was {want_status})"
    if want_status != "running":
        return None
    sleep(settle)
    states = app_updates._containers(urn)
    if not states or "restarting" in states or states.count("running") < 1:
        return f"its containers are not up ({', '.join(states) or 'none'})"
    ep = app_updates._endpoint(c, rt, new)
    if ep:
        deadline = time.monotonic() + probe_seconds
        while not app_updates._probe(ep[0], ep[1], 10):
            if time.monotonic() >= deadline:
                return ("its MCP endpoint does not answer" if ep[1] else "its health check fails") + f" ({ep[0]})"
            sleep(5)
    return None


def _old_is_back(c, rt, old: str, status: str, port, reg: dict | None, answered_before: bool | None, *,
                 settle: float, probe_seconds: float, sleep=time.sleep) -> str | None:
    """None when the old app is back as it was before the move: Runtipi reports it in its old status on its old
    port, its containers are up and, when it answered before, its health check / MCP endpoint answers again.
    Otherwise what is still wrong (#1053: `rolled_back` means this, never "every box refresh worked")."""
    from . import app_updates, cli
    urn = f"{old}:{cli.STORE}"
    row = (rt.app(urn) or {}).get("app") or {}
    if row.get("status") != status:
        return f"{old} is {row.get('status') or 'missing'} (it was {status})"
    if port and str(row.get("port")) != str(port):
        return f"{old} is on port {row.get('port')} (it was on {port})"
    if status != "running":
        return None
    sleep(settle)
    states = app_updates._containers(urn)
    if not states or "restarting" in states or states.count("running") < 1:
        return f"{old}'s containers are not up ({', '.join(states) or 'none'})"
    if not answered_before:
        return None
    ep = None
    for a in (reg or {}).get("apps") or []:
        if a.get("id") == old:
            ep = (str(a["health"]), False) if a.get("health") else \
                (str(a["mcp"]["url"]), True) if (a.get("mcp") or {}).get("url") else None
    ep = ep or app_updates._endpoint(c, rt, old)
    if ep:
        deadline = time.monotonic() + probe_seconds
        while not app_updates._probe(ep[0], ep[1], 10):
            if time.monotonic() >= deadline:
                return f"{old} does not answer at {ep[0]}"
            sleep(5)
    return None


def migrate(c=None, old: str = "", new: str | None = None, *, dry_run: bool = False, settle: float = 15,
            probe_seconds: float = 120, backup_root: Path | None = None, repo: str | None = None,
            staging: bool = False) -> dict:
    """Move installed app `old` to id `new` (default: what its source now publishes). See the module docstring."""
    from . import cli
    c = c or cli.Config()
    home = Path(c.home)
    home.mkdir(parents=True, exist_ok=True)
    lock = open(home / LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return {"error": "another app rename is running"}
    try:
        return _migrate(c, old, new, dry_run=dry_run, settle=settle, probe_seconds=probe_seconds,
                        backup_root=backup_root, repo=repo, staging=staging)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _migrate(c, old, new, *, dry_run, settle, probe_seconds, backup_root, repo=None, staging=False):
    from . import cli, network, recipe_dir
    store = cli.STORE
    rt = c.runtipi()
    if not ID.fullmatch(old or ""):
        return {"error": f"bad app id {old!r}"}
    have = cli.installed_ids(rt)
    if old not in have:
        return {"error": f"{old} is not installed"}
    if new is None:
        found = [d for d in due(c, rt, only=[old]) if d["from"] == old]
        if not found:
            return {"error": f"{old}: its source does not publish a renamed app (wizard.md renamed_from: [{old}])"}
        new = found[0]["to"]
        if found[0].get("finish"):
            return _finish(c, rt, old, new, dry_run=dry_run)
        if found[0].get("staging"):
            staging = True
            repo = repo or found[0]["repo"]   # a staging copy moves to the released app's repo, not its own source
    if not ID.fullmatch(new) or new == old:
        return {"error": f"bad new id {new!r}"}
    if new in have:
        row_status = {a: ((rt.app(f"{a}:{store}") or {}).get("app") or {}).get("status") for a in (old, new)}
        half = _half_done(c, old, row_status)
        if half and half["to"] == new and repo is None:
            return _finish(c, rt, old, new, dry_run=dry_run)
        return {"error": f"{new} is already installed"}
    old_urn, new_urn = f"{old}:{store}", f"{new}:{store}"
    row = (rt.app(old_urn) or {}).get("app") or {}
    saved = dict(row.get("config") or {})
    old_port, old_status = row.get("port"), row.get("status")
    if old_status not in ("running", "stopped"):
        return {"error": f"{old} is {old_status}; try again when it is running or stopped"}
    if repo is not None and not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo):
        return {"error": f"bad repo {repo!r} (owner/name)"}
    if new is None and repo:
        return {"error": "--repo needs the new id"}
    rec = _new_record(c, old, new, repo)
    if rec.get("id") != new:
        return {"error": f"the source of {old} publishes {rec.get('id')}, not {new}"}
    info = (rt.app(new_urn) or {}).get("info") or {}   # fetches the new recipe into the store folder
    w = _wizard_md(c, new)
    if old not in renamed_from(w):
        return {"error": f"{new} does not declare renamed_from: [{old}] in its wizard.md; refusing to move {old}'s data"}
    try:
        po, pn = _paths(store, old), _paths(store, new)
    except RenameError as e:
        return {"error": f"{e}; nothing was changed"}
    if _host_data(c, old) and not rt_nonempty_dir(po["data"]):
        return {"error": f"{old}'s data is on this box but not at {po['data']} inside the runtipi container; "
                         "refusing to move it (nothing was changed)"}
    if rt_nonempty_dir(pn["data"]) or rt_exists(pn["user"]):
        return {"error": f"{new} already has data or settings on this box ({pn['data']}); nothing was changed"}
    wos = Path(c.home)   # <wizard-os home>
    router = f"{app_data_dir()}/{store}/wizard-connection-router/data/routes.json"
    plan = {"from": old, "to": new, "name": w.get("name") or info.get("name") or new, "status": old_status,
            "port": old_port, "data": po["data"], "settings": sorted(k for k in saved if k.isupper())}
    if dry_run:
        return {"dry_run": True, **plan}

    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bdir = Path(backup_root or (wos / "renames")) / f"{old}-to-{new}-{ts}"
    bdir.mkdir(parents=True, exist_ok=False)
    bdir.chmod(0o700)
    files = {"grants": "/data/state/wizard-grants.json", "router": router,
             "override": po["user"] + "/docker-compose.yml"}
    saved_files: dict[str, bytes | None] = {k: rt_read(p) for k, p in files.items()}
    local = {"routes": wos / "routes.json", **{f: wos / f for f in CARRY_STATE_FILES + OWNER_UI_FILES}}
    saved_local = {k: (p.read_bytes() if p.is_file() else None) for k, p in local.items()}
    agent_files = _agent_state_files(c)
    saved_agent = {k: _fread(c, p) for k, (p, _fn) in agent_files.items()}
    for k, v in {**saved_files, **saved_local, **{k.replace(":", "-"): v for k, v in saved_agent.items()}}.items():
        if v is not None:
            (bdir / f"{k}.bak").write_bytes(v)
    (bdir / "app.json").write_text(json.dumps({"from": old, "to": new, "port": old_port, "status": old_status,
                                               "config": saved, "files": files,
                                               "local": {k: str(p) for k, p in local.items()}}, indent=2))
    (bdir / "app.json").chmod(0o600)
    before = {"files": 0, "bytes": 0}
    # Whether the old app answered before the move: a rollback then proves it answers again (an app whose check
    # never answered here, e.g. one that refuses loopback hosts, is judged by Runtipi's status, port and containers).
    from . import app_updates
    answered_before = app_updates.baseline(c, rt, old, old_status, endpoint=app_updates._endpoint,
                                           probe=app_updates._probe)
    steps: list[str] = []
    added: dict = {"secret": None, "host_access": False}
    log = lambda s: (steps.append(s), print(f"rename {old} -> {new}: {s}", file=sys.stderr, flush=True))  # noqa: E731

    def rollback(reason: str) -> dict:
        errs = []
        for name, fn in (
            ("uninstall new", lambda: (rt.uninstall(new_urn), rt.wait_status(new_urn, {"missing"}, 300))
             if new in cli.installed_ids(rt) else None),
            ("drop new data", lambda: _sh('rm -rf "$1" "$2"', pn["data"], pn["user"])),
            ("restore files", lambda: [rt_write(files[k], v) for k, v in saved_files.items() if v is not None]),
            ("restore owner files", lambda: [local[k].write_bytes(v) for k, v in saved_local.items() if v is not None]),
            ("restore agent access", lambda: [_fwrite(c, agent_files[k][0], v) for k, v in saved_agent.items()
                                              if v is not None]),
            ("drop copied passwords", lambda: added["secret"].unlink() if added["secret"] else None),
            ("host access", lambda: network.set_host_access_allowed(c.home, new, False) if added["host_access"] else None),
            ("old port back", lambda: rt.req("PATCH", f"/app-lifecycle/{old_urn}/update-config",
                                             {**saved, "port": old_port}, timeout=120) if old_port else None),
            ("start old", lambda: (rt.start(old_urn), rt.wait_status(old_urn, {"running"}, 300))
             if old_status == "running" else None),
        ):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - every step is tried
                errs.append(f"{name}: {type(e).__name__}: {str(e)[:160]}")
        # The box-wide refreshes come last and only warn: they read every installed app, so one other app's
        # unreadable folder must never make a restored app look half-moved (#1053).
        warns, reg = [], None
        try:
            net = cli.network_step(c, rt) or {}
            warns += [f"networks: {e}" for e in net.get("errors") or []]
        except Exception as e:  # noqa: BLE001
            warns.append(f"networks: {type(e).__name__}: {str(e)[:160]}")
        try:
            reg = cli.write_registry(c, rt)
            warns += [f"registry: {w}" for w in (reg or {}).get("warnings") or []]
        except Exception as e:  # noqa: BLE001
            warns.append(f"registry: {type(e).__name__}: {str(e)[:160]}")
        back = _old_is_back(c, rt, old, old_status, old_port, reg, answered_before,
                            settle=settle, probe_seconds=probe_seconds)
        ok = not errs and back is None
        (bdir / "result.json").write_text(json.dumps({"rolled_back": ok, "reason": reason, "steps": steps,
                                                      "rollback_errors": errs, "old_app": back or "back",
                                                      "warnings": warns}, indent=2))
        return {"from": old, "to": new, "rolled_back": ok, "error": reason, "steps": steps,
                **({"rollback_errors": errs} if errs else {}), **({"old_app": back} if back else {}),
                **({"warnings": warns} if warns else {}), "backup": str(bdir)}

    try:
        if old_status == "running":
            res = cli.app_lifecycle(c, "stop", old)
            if res.get("error"):
                raise RenameError(f"could not stop {old}: {res['error']}")
            log("old app stopped")
        if old_port:
            park = cli.free_port(int(old_port) + 1000 if int(old_port) < 64000 else 20000, avoid={int(old_port)})
            rt.req("PATCH", f"/app-lifecycle/{old_urn}/update-config", {**saved, "port": park}, timeout=120)
            log(f"old app's port {old_port} parked on {park}")
        # measured once the old app is stopped and its settings (app.env) rewritten for the parked port
        before.update(rt_tree_summary(po["data"]))
        rt_copy_tree(po["data"], pn["data"]) if rt_exists(po["data"]) else None
        after = rt_tree_summary(pn["data"])
        if after != before:
            raise RenameError(f"the data copy is incomplete ({after} of {before})")
        if not before["files"] and _host_data(c, old):
            raise RenameError(f"no files of {old}'s data were found to copy ({po['data']}), but its folder on this "
                              "box is not empty")
        log(f"data copied ({before['files']} files, {before['bytes']} bytes)")
        if rt_exists(po["user"]):
            rt_copy_tree(po["user"], pn["user"])
            ov = saved_files.get("override")
            if ov is not None:
                text = rename_compose_override(ov.decode(), old, new, _recipe_services(c, new))
                text = drop_image_pins(text) if staging else text
                rt_write(pn["user"] + "/docker-compose.yml", text.encode())
            log("owner settings copied")
        if (g := saved_files["grants"]) is not None:
            doc = json.loads(g)
            rt_write(files["grants"], (json.dumps(rename_in_grants(doc, old, new), indent=2) + "\n").encode())
            log("connections carried")
        if (r := saved_files["router"]) is not None:
            doc = json.loads(r)
            rt_write(router, (json.dumps(rename_in_router(doc, old, new), indent=2) + "\n").encode())
            log("Connection Router routes carried")
        if (r := saved_local["routes"]) is not None:
            doc = json.loads(r)
            fixed = rename_in_routes(doc, old, new)
            local["routes"].write_text(json.dumps(fixed, indent=2) + "\n")
            view = (fixed.get(new) or {}).get("view")
            log("gateway route carried" + (f" (still served at {view})" if view else ""))
        for f in CARRY_STATE_FILES:
            if (s := saved_local[f]) is not None:
                local[f].write_text(json.dumps(rename_in_updates_state(json.loads(s), old, new),
                                               indent=2) + "\n")
        for f in OWNER_UI_FILES:
            if (s := saved_local[f]) is not None:
                try:
                    doc = json.loads(s)
                except ValueError:
                    continue
                if (fixed := rename_in_owner_ui(doc, old, new)) != doc:
                    local[f].write_text(json.dumps(fixed, indent=2) + "\n")
                    log(f"{f} carried")
        carried = []
        for k, (path, fn) in agent_files.items():
            raw = saved_agent[k]
            if raw is None:
                continue
            try:
                doc = json.loads(raw)
            except ValueError:
                continue
            if isinstance(doc, dict) and (fixed := fn(doc, old, new)) != doc:
                _fwrite(c, path, (json.dumps(fixed, indent=2) + "\n").encode())
                carried.append(k)
        if carried:
            log("agent access carried (" + ", ".join(carried) + ")")
        if old in network.host_access_allowed(c.home) and new not in network.host_access_allowed(c.home):
            network.set_host_access_allowed(c.home, new, True)
            added["host_access"] = True
        sec_old, sec_new = Path(c.secrets) / f"{old}.json", Path(c.secrets) / f"{new}.json"
        if sec_old.is_file() and not sec_new.exists():
            # generated passwords (build_form): a later reinstall of the new id reuses them; the old file stays
            sec_new.write_bytes(sec_old.read_bytes())
            sec_new.chmod(0o600)
            added["secret"] = sec_new
            log("saved passwords copied")
        base = {k: v for k, v in saved.items() if k != "port"}
        if old_port:
            base["port"] = int(old_port)
        with recipe_dir.held(c.home, Path(c.runtipi_root) / "repos" / cli.STORE / "apps" / new):   # #2013
            res = cli.install(c, new, {k: str(v) for k, v in saved.items() if k.isupper() and v is not None},
                              _record=rec, _form_base=base)
        log(f"new app installed ({res.get('status')})")
        _record_source(c, new, rec)
        if res.get("status") == "running" and old_status == "stopped":
            cli.app_lifecycle(c, "stop", new)
        problem = _verify(c, rt, new, old_status, settle=settle, probe_seconds=probe_seconds)
        if problem:
            raise RenameError(problem)
        log("new app verified")
    except (Exception, SystemExit) as e:  # noqa: BLE001 - anything before the old app goes is rolled back
        return rollback(f"{type(e).__name__}: {e}"[:400] if not isinstance(e, RenameError) else str(e))

    # The new app works. Keep the old data under a dated name, then uninstall the old app.
    result = {"from": old, "to": new, "name": plan["name"], "renamed": True, "steps": steps, "backup": str(bdir),
              "port": old_port, "data": {"files": before["files"], "bytes": before["bytes"]}}
    return _retire(c, rt, old, new, result, log, bdir)


# Runtipi can be busy (another app's update holds its queue) when the old app's uninstall is asked: ask once more,
# waiting longer, before leaving the old app beside the new one (#832).
UNINSTALL_WAITS = (300, 600)


def _retire(c, rt, old: str, new: str, result: dict, log, bdir: Path) -> dict:
    """The last step of a move, once the new app works: keep the old data as <old>.old-<date>, uninstall the old app,
    point the box's bookkeeping at the new id. Run again by `_finish` when an earlier move stopped here."""
    from . import cli
    store = cli.STORE
    po = _paths(store, old)
    old_urn = f"{old}:{store}"
    grants = "/data/state/wizard-grants.json"
    keep = f"{po['data']}.old-{time.strftime('%Y%m%d', time.gmtime())}"
    try:
        if rt_exists(po["data"]):
            n = 1
            while rt_exists(keep if n == 1 else f"{keep}.{n}"):
                n += 1
            keep = keep if n == 1 else f"{keep}.{n}"
            rt_move(po["data"], keep)
            result["old_data"] = keep
        if not result.get("old_data") and _host_data(c, old):
            # Runtipi's uninstall deletes app-data/<store>/<old>: never let it go unless it was kept above (#869)
            raise RenameError(f"its data was not kept as {keep}")
        st, err = None, None
        for wait in UNINSTALL_WAITS:
            try:
                rt.uninstall(old_urn)
                err = None
            except Exception as e:  # noqa: BLE001 - Runtipi busy or slow to answer: check, then ask once more
                err = e
            st = rt.wait_status(old_urn, {"missing"}, wait)
            if st == "missing":
                break
        if st != "missing":
            raise RenameError(f"the old app is {st}" + (f" ({type(err).__name__}: {err})" if err else ""))
        log("old app uninstalled")
        # The App Manager's own bookkeeping may have noted the old id again while it was going; point it at the new.
        g = rt_read(grants)
        if g is not None:
            fixed = rename_in_grants(json.loads(g), old, new)
            if fixed != json.loads(g):
                rt_write(grants, (json.dumps(fixed, indent=2) + "\n").encode())
    except Exception as e:  # noqa: BLE001 - the new app stays; the old one is left stopped with its data
        if result.get("old_data") and not rt_exists(po["data"]):
            try:
                rt_move(keep, po["data"])
                result.pop("old_data")
            except Exception:  # noqa: BLE001
                pass
        result["warning"] = (f"{new} works, but {old} was not removed ({str(e)[:200]}); the next app update tries "
                             f"again, or remove it with `wam uninstall {old}`")
    try:
        cli.network_step(c, rt)
        cli.write_registry(c, rt)
    except Exception as e:  # noqa: BLE001
        result.setdefault("warning", f"registry refresh: {str(e)[:160]}")
    (bdir / "result.json").write_text(json.dumps(result, indent=2))
    return result


def _finish(c, rt, old: str, new: str, *, dry_run: bool) -> dict:
    """Finish a move an earlier run left half done (#832): the new app is installed and works, the old one is still
    installed and stopped. Its data was already copied (the move's own record says so), so only the old app goes."""
    bdir = _move_dirs(c, old, new)[0]
    name = _installed_wizard_md(c, new).get("name") or new
    from . import cli
    try:
        po, pn = _paths(cli.STORE, old), _paths(cli.STORE, new)
    except RenameError as e:
        return {"from": old, "to": new, "error": f"{e}; nothing was changed"}
    # An earlier move may have installed the new app without copying the old data (#869); Runtipi's install writes
    # app.env into the new folder anyway, so only every old file being there proves the copy. Never retire it then.
    have = rt_files(po["data"])
    if (not have and _host_data(c, old)) or not have <= rt_files(pn["data"]):
        return {"from": old, "to": new, "error": f"{new} does not have all of {old}'s data ({pn['data']}); "
                                                 f"{old} is kept as it is (nothing was changed)"}
    if dry_run:
        return {"dry_run": True, "from": old, "to": new, "name": name, "finish": True, "backup": str(bdir)}
    steps: list[str] = []
    log = lambda s: (steps.append(s), print(f"rename {old} -> {new}: {s}", file=sys.stderr, flush=True))  # noqa: E731
    log(f"finishing the move started in {bdir.name}")
    result = {"from": old, "to": new, "name": name, "renamed": True, "finished": True, "steps": steps,
              "backup": str(bdir)}
    return _retire(c, rt, old, new, result, log, bdir)


def rename_due(c=None, rt=None, only: list[str] | None = None, wait: bool = False) -> list[dict]:
    """The nightly app-update run: move every installed app its source has renamed. One at a time, each verified
    or rolled back on its own. `only`: an update asked for by id moves just those apps (an explicit request, so
    the nightly holds do not apply; system apps still move only with the WizardOS release)."""
    from . import app_updates, cli
    c = c or cli.Config()
    rt = rt or c.runtipi()
    out = []
    rows = due(c, rt, nightly=not only, **({"only": list(only)} if only else {}), **({"wait": True} if wait else {}))
    if only:
        rows = [d for d in rows if d["from"] in only and d["from"] not in app_updates.SYSTEM_APPS]
    for d in rows:
        print(f"renaming {d['from']} -> {d['to']}", file=sys.stderr, flush=True)
        try:
            extra = {"repo": d["repo"], "staging": True} if d.get("staging") else {}
            out.append(migrate(c, d["from"], d["to"], **extra))
        except Exception as e:  # noqa: BLE001 - one app never stops the others
            out.append({"from": d["from"], "to": d["to"], "error": f"{type(e).__name__}: {e}"[:300]})
        out[-1].setdefault("name", d.get("name"))
    return out
