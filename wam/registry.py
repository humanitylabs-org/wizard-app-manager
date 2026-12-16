"""apps.json: the one list of installed Wizard apps. The App Manager writes it; the Agent Service and Wizard UX read it.

Source of truth is the Wizard App Manager itself: for each installed app from the Wizard store, the files it fetched
from the index live in <runtipi>/apps/<store>/<id>/ (installed copy) and <runtipi>/repos/<store>/apps/<id>/ (store copy,
with wizard.md and SKILL.md).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import threading
import time
from pathlib import Path

import yaml

SCHEMA = 2
# Written into the same skills/ folder by the Agent Service and the wizard-os Hermes plugin (kernel.py
# JOB_SKILL_PREFIX / JOB_STAMP). registry.write must never prune them.
ROUTING_SKILL_PREFIX = "wizard-job-"
ROUTING_STAMP = ".wizard-jobs"


def home() -> Path:
    return Path(os.environ.get("WIZARD_OS_HOME", Path.home() / ".wizard-os")).expanduser()


def _front(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    return (yaml.safe_load(m.group(1)) or {}) if m else {}


def _is_file(p: Path) -> bool:
    """Path.is_file(), except that a folder this user may not enter raises PermissionError on every Python
    (3.12 raises it from is_file(), 3.14 quietly answers False), so the caller can tell "missing" from "unreadable"."""
    try:
        return stat.S_ISREG(os.stat(p).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _unreadable(e: BaseException) -> str:
    return f"{type(e).__name__}: {getattr(e, 'strerror', None) or e}"[:160]


def app_meta(runtipi_root: Path, store: str, app_id: str, problems: list | None = None) -> dict | None:
    """Installed wizard.md + config.json; the store copy is only a legacy fallback.

    One app's folder that can't be read (a root-owned 0700 recipe folder after a Runtipi restore, a broken
    wizard.md) never fails the caller (#1053): that copy is skipped, the store copy is tried instead, and the reason
    goes into `problems` (and into the result as `unreadable` when the store copy stood in)."""
    installed = runtipi_root / 'apps' / store / app_id
    why = None
    for d in (installed, runtipi_root / "repos" / store / "apps" / app_id):
        wm = d / "wizard.md"
        try:
            if not _is_file(wm):
                continue
            w = _front(wm.read_text())
            cfg = json.loads((d / "config.json").read_text()) if _is_file(d / "config.json") else {}
            try:
                identity = installed if _is_file(installed / '.wizard-source') else d
            except PermissionError:
                identity = d
            src = json.loads((identity / '.wizard-source').read_text()) if _is_file(identity / '.wizard-source') else {}
            commit = (identity / '.wizard-commit').read_text().strip() if _is_file(identity / '.wizard-commit') else None
        except (OSError, ValueError, yaml.YAMLError) as e:
            why = why or f"{d.relative_to(runtipi_root)} can't be read ({_unreadable(e)})"
            continue
        if not isinstance(src, dict):
            src = {}
        repo, source = src.get('repo'), src.get('source')
        if src.get('local') or (isinstance(repo, str) and repo.startswith('local/')):
            source = 'local'
        elif not isinstance(source, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', source):
            source = 'standard'  # legacy installs without a recorded source stay Public
        if why and problems is not None:
            problems.append(f"{app_id}: {why}; shown from its store copy")
        return {"w": w if isinstance(w, dict) else {}, "cfg": cfg if isinstance(cfg, dict) else {}, "dir": d,
                "repo": repo, "commit": commit, "source": source, "private": src.get("private") is True,
                **({"unreadable": why} if why else {})}
    if why and problems is not None:
        problems.append(f"{app_id}: {why}; left out of apps.json until it can be read")
    return None


def routes(root: Path | None = None) -> dict:
    """Owner routing for app views, from <wizard-os home>/routes.json:
        {"wisdom": {"view": "/wisdom-next/", "staged_as": "wisdom-next"}}
    `view` is the same-origin path the box gateway serves the app at (phones never reach a raw host port).
    `staged_as` lists a side-by-side install under its own launcher id until the owner cuts it over, so it never
    shadows the owner's existing tile of the same id."""
    f = (root or home()) / "routes.json"
    try:
        data = json.loads(f.read_text()) if f.is_file() else {}
    except Exception:  # noqa: BLE001
        return {}
    ok = {}
    for app_id, r in (data.items() if isinstance(data, dict) else []):
        if not isinstance(r, dict):
            continue
        view = r.get("view")
        staged = r.get("staged_as")
        ok[app_id] = {
            "view": view if isinstance(view, str) and not view.startswith("//") and
            ".." not in view.split("/") and re.fullmatch(r"/[A-Za-z0-9._~/#-]*", view) else None,
            "staged_as": staged if isinstance(staged, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", staged) else None,
        }
    return ok


def _switches(w: dict) -> str | None:
    from .app_switches import parse
    return parse(w.get("switches")) if isinstance(w, dict) else None


def _agent_binding(w: dict):
    """wizard.md `agent_binding` (wizard-os spec/AGENTS.md section 7) as the Agent Service reads it from apps.json:
    `true`, or `{required, purpose}` with only those two keys. A malformed value is dropped here, never the app
    (`wam check` reports it). Without it the Service answers 409 binding_not_declared and the app can't deliver (#1054)."""
    value = w.get("agent_binding") if isinstance(w, dict) else None
    if value is True:
        return True
    if not isinstance(value, dict):
        return None
    return {"required": value.get("required") is True, "purpose": str(value.get("purpose") or "").strip()[:120]}


def _personal_data(w: dict):
    """wizard.md `personal_data` (wizard-os spec/WIZARD_MD.md "Personal data", wizard-os#929): the app holds the owner's
    personal data. A one-line phrase of what it reads ("reads your email", at most 80 characters) or `true`. Anything
    else (false, empty, a list or a map) is dropped here, never the app. Only a label: unlike `privacy: private` it
    changes nothing about which agents can use the app; the Privacy check and the install sheet's private AI card read
    it, each behind its own switch."""
    value = w.get("personal_data") if isinstance(w, dict) else None
    if value is True:
        return True
    if not isinstance(value, str):
        return None
    line = " ".join(value.split())[:80].strip().rstrip(".")
    return line or None


def _short_name(w: dict) -> str | None:
    """wizard.md `short_name` (wizard-os spec/WIZARD_MD.md "Short name", wizard-ux#2363): the name shells show where
    space is tight (the phone's bottom bar tabs). One line of 1-20 characters without control characters, spaces
    collapsed; anything else (too long, a list, a number, blank) is dropped here, never the app, and shells use `name`."""
    value = w.get("short_name") if isinstance(w, dict) else None
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value):
        return None
    line = " ".join(value.split())
    return line if 0 < len(line) <= 20 else None


# Browser permissions an app frame may be granted (wizard-os spec/WIZARD_MD.md, wizard-ux#1629). The shell's
# switch wizard/app-location decides whether a declared one is used; apps.json only carries the declaration.
BROWSER_PERMISSIONS = ("geolocation",)


def _permissions(w: dict) -> list[str]:
    """wizard.md `permissions` reduced to the known browser permissions, in a fixed order. Anything else (unknown
    values, a non-list, wrong case) is dropped here, never the app (`wam check` reports a malformed list)."""
    value = w.get("permissions") if isinstance(w, dict) else None
    if not isinstance(value, list):
        return []
    return [p for p in BROWSER_PERMISSIONS if p in {v for v in value if isinstance(v, str)}]


# Other sites' links an app opens itself (wizard-os spec/WIZARD_MD.md "Links the app opens", wizard-ux#3037). The
# shell's switch wizard/app-links decides whether a declaration is used; apps.json only carries the cleaned list.
_LINK_MATCH = re.compile(r"^https?://(?:[a-z0-9-]+\.)*[a-z0-9-]+(?::[0-9]{1,5})?/[A-Za-z0-9\-._~%!$&'()*+,;=:@/]*$")
_LINK_OPEN = re.compile(r"^/(?!/)[^\s\\]*$")


def _opens_links(w: dict) -> list[dict]:
    """wizard.md `opens_links` reduced to well-formed `{match, open}` entries (at most 16). A malformed entry is
    dropped here, never the app: `match` is an http(s) link pattern with one exact host and `*` only in the path,
    `open` an address inside the app's own view (starts with one `/`, no `..` segment), each at most 200 characters."""
    value = w.get("opens_links") if isinstance(w, dict) else None
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if not isinstance(item, dict):
            continue
        match, target = item.get("match"), item.get("open")
        if not (isinstance(match, str) and isinstance(target, str) and len(match) <= 200 and len(target) <= 200):
            continue
        if not _LINK_MATCH.match(match) or not _LINK_OPEN.match(target):
            continue
        if ".." in target.split("?", 1)[0].split("#", 1)[0].split("/"):
            continue
        out.append({"match": match, "open": target})
        if len(out) == 16:
            break
    return out


def _owner_proof(w: dict) -> dict | None:
    from . import owner_proof
    try:
        return owner_proof.parse(w)
    except ValueError:
        return None


def build(installed: list[dict], store: str, host: str, runtipi_root: Path, *, owner_proof_enabled: bool = False) -> dict:
    apps = []
    problems: list[str] = []   # apps whose folder can't be read: reported, never a reason to fail the others (#1053)
    for row in installed:
        app = row.get("app") or {}
        info = row.get("info") or {}
        urn = info.get("urn") or ""
        name, _, st = urn.partition(":")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", st) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            continue
        meta = app_meta(runtipi_root, st, name, problems)
        if not meta or (st != store and not meta.get("private")):
            continue
        # A fork can retain its canonical app id in a Git-backed store without the
        # public index replacing its recipe. Project its actual installed identity.
        if any(a["id"] == name for a in apps):
            raise ValueError(f"Duplicate installed Wizard app id: {name}")
        w, cfg = meta["w"], meta["cfg"]
        from .wizardmd import home_screen, voice_names
        from .app_rename import renamed_from
        try:
            spoken = voice_names(w)
        except ValueError:
            spoken = []  # optional field: a bad list drops the names, never the app or the registry (wam check reports it)
        try:
            pins = home_screen(w)
        except ValueError:
            pins = {}  # same contract: a bad block drops the capability only
        from . import chats_views
        chats = chats_views.installed(meta['dir'], w, meta['commit'])
        port = app.get("port") or cfg.get("port")
        mcp = w.get("mcp") or None
        view = w.get("view") or None
        apps.append({
            "id": name, "name": w.get("name", name), "type": w.get("type"), "category": w.get("category"),
            "version": str(w.get("version", "")), "status": app.get("status"), "urn": urn,
            "repo": meta["repo"], "commit": meta["commit"], "source": meta["source"],
            "provides": w.get("provides") or [], "uses": w.get("uses") or [], "needs": w.get("needs") or [],
            "receives_voice_input": w.get("receives_voice_input") is True,
            "summary": w.get("summary", ""),
            # Optional (wizard-ux#2363): the name for tight spots such as the bottom bar's tabs; shells fall back to `name`.
            **({"short_name": sn} if (sn := _short_name(w)) else {}),
            **({"voice_names": spoken} if spoken else {}),
            **({"home_screen": pins} if pins else {}),
            # Declared browser permissions (today only geolocation): the shell lets this app's frame ask for them.
            **({"permissions": perms} if (perms := _permissions(w)) else {}),
            # Other sites' links the app opens itself (wizard-ux#3037): the shell opens a matching tapped link here.
            **({"opens_links": links} if (links := _opens_links(w)) else {}),
            # Earlier ids the app declares (wizard.md renamed_from): the shell keeps a home-screen pin or link made under
            # an old id opening this app after `wam app-rename` (wizard-ux issue 1471).
            **({"renamed_from": old_ids} if (old_ids := [x for x in renamed_from(w) if x != name]) else {}),
            "shares": w.get("shares") or [], "mounts": w.get("mounts") or [],
            **({'chats_view': {**chats, 'module': f"/wizard/v1/chats-views/{name}/{chats['sha256']}.js"},
                '_chats_src': str(meta['dir'] / chats['module'])} if chats else {}),
            **({"private_inference": w["private_inference"]} if "private_inference" in w else {}),
            # Optional tag (James, 23 Oct 2026): `privacy: private` keeps the app off every non-private agent until
            # the owner ticks one. Anything else, or no line at all, is a standard app.
            **({"privacy": "private"} if str(w.get("privacy", "")).strip().lower() == "private" else {}),
            # Optional label (wizard-os#929): the app holds personal data, with a line of what it reads.
            **({"personal_data": pd} if (pd := _personal_data(w)) is not None else {}),
            # Optional (wizard-os spec/OWNER_PROOF.md): the platform's owner edge signs this app's owner requests.
            # A malformed declaration is dropped here (wam check reports it), so the app keeps its own sign-in.
            **({"owner_proof": proof} if owner_proof_enabled and (proof := _owner_proof(w)) else {}),
            # Optional (wizard-os docs/APP_SWITCHES.md): the app's feature-switch endpoint, merged into the box's one
            # switch catalog (app_switches.py) so the Tracker's Try it can flip it.
            **({"switches": sw} if (sw := _switches(w)) else {}),
            # Optional (wizard-os spec/AGENTS.md section 7): the app delivers work to the agent the owner binds it to.
            **({"agent_binding": ab} if (ab := _agent_binding(w)) is not None else {}),
            "mcp": None if not mcp else {
                "url": f"http://{host}:{port}{mcp.get('path', '/mcp')}",                 # from the host / Agent Service
                "internal": f"http://{name}:{mcp.get('port')}{mcp.get('path', '/mcp')}",   # from another app
                "transport": mcp.get("transport", "streamable-http"),
            },
            "skill": f"skills/{name}/SKILL.md" if (meta["dir"] / "SKILL.md").is_file() else None,
            "view": None if not view else {"url": f"http://{host}:{port}{view.get('path', '/')}"},
            "health": f"http://{host}:{port}{w['health']}" if w.get("health") else None,
            "_skill_src": str(meta["dir"] / "SKILL.md") if (meta["dir"] / "SKILL.md").is_file() else None,
        })
    apps.sort(key=lambda a: a["id"])
    slots: dict[str, list[str]] = {}
    for a in apps:
        for s in a["provides"]:
            slots.setdefault(s, []).append(a["id"])
    return {"schema": SCHEMA, "updated_at": int(time.time()), "store": store, "apps": apps,
            "slots": {k: {"default": v[0], "candidates": v} for k, v in sorted(slots.items())},
            **({"warnings": problems} if problems else {})}


def public_projection(reg: dict) -> dict:
    """Exclude copy-only app metadata from every JSON serialization boundary."""
    return {**reg, "apps": [{k: v for k, v in a.items() if not k.startswith("_")} for a in reg["apps"]]}


def is_projection(reg: dict) -> bool:
    """True for a registry re-read from apps.json: `build` gives every app a `_skill_src` key (None when it ships no
    SKILL.md) and the public projection strips it. An empty app list is never treated as one, so a box whose apps are
    all gone still has their skills removed."""
    apps = reg.get("apps") or []
    return bool(apps) and not any("_skill_src" in a for a in apps)


def read_grants_file(path: Path) -> list | None:
    """Read public grant metadata when accessible; never require root-owned backend state."""
    try:
        doc = json.loads(path.read_text())
        grants = doc.get('grants') if isinstance(doc, dict) else None
        return grants if isinstance(grants, list) else None
    except (OSError, ValueError):
        return None


def write_skills(sk: Path, apps: list) -> None:
    """Project each installed app's SKILL.md into skills/<app>/ without a moment where a still-installed app's skill
    is missing. Readers run concurrently with this: Hermes' skill loader, `wizard link`'s collision check, and other
    registry writers (the App Manager's network watcher rewrites the registry after every app start, e.g. while the
    installer recreates connection apps). Each file is replaced atomically; only folders of apps that are gone are
    removed, and two writers at once never fail on each other's folders."""
    # get, not pop: write_registry writes twice and the second pass must copy skills too
    want = {a["id"]: a["_skill_src"] for a in apps
            if a.get("_skill_src") and not a["id"].startswith(ROUTING_SKILL_PREFIX)}
    for entry in list(sk.iterdir()):
        # skills/ is shared: the Agent Service / wizard-os Hermes plugin keep the wizard-job-* routing
        # skills (and their stamp) here. Only per-app skill folders are ours to prune.
        if entry.name.startswith(ROUTING_SKILL_PREFIX) or entry.name == ROUTING_STAMP:
            continue
        if entry.name in want and entry.is_dir() and not entry.is_symlink():
            for inner in list(entry.iterdir()):   # an app folder holds only its SKILL.md (and writers' temp files)
                if inner.name == "SKILL.md":
                    continue
                if inner.name.startswith(".SKILL.md."):   # another writer's temp file: leave it unless it is stale
                    try:
                        if time.time() - inner.lstat().st_mtime < 300:
                            continue
                    except OSError:
                        continue
                if inner.is_dir() and not inner.is_symlink():
                    shutil.rmtree(inner, ignore_errors=True)
                else:
                    inner.unlink(missing_ok=True)
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
    for app_id, src in want.items():
        d = sk / app_id
        d.mkdir(exist_ok=True)
        tmp = d / f".SKILL.md.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, d / "SKILL.md")
        finally:
            tmp.unlink(missing_ok=True)


def write(reg: dict, root: Path | None = None) -> Path:
    root = root or home()
    root.mkdir(parents=True, exist_ok=True)
    sk = root / "skills"
    from . import chats_views
    chats_views.publish(reg, root)
    reg.setdefault('slots', {}).setdefault('chats', {'default': chats_views.BUILTIN, 'candidates': []})
    if chats_views.BUILTIN not in reg['slots']['chats']['candidates']:
        reg['slots']['chats']['candidates'].insert(0, chats_views.BUILTIN)
        reg['slots']['chats']['default'] = chats_views.BUILTIN
    sk.mkdir(exist_ok=True)
    if not is_projection(reg):
        write_skills(sk, reg["apps"])
    # else: a re-read apps.json (public projection, no `_skill_src`) carries no skill sources. Copying from it would
    # look like "no app has a skill" and prune every skills/<app>/ folder (#596: Store install/update emptied
    # ~/.wizard-os/skills). The skills a build wrote stay as they are.
    prev = root / "apps.json"
    old = {}
    if prev.is_file():
        try:
            old = json.loads(prev.read_text())
        except Exception:  # noqa: BLE001
            old = {}
    for slot, val in (old.get("slots") or {}).items():   # keep owner slot choices across rewrites
        if slot in reg["slots"] and val.get("default") in reg["slots"][slot]["candidates"]:
            reg["slots"][slot]["default"] = val["default"]
    tmp = root / f".apps.json.{os.getpid()}.{threading.get_ident()}.tmp"   # unique: registry writers can overlap
    owner = routes(root)
    owner_routes_enabled = (root / "routes.json").exists()

    def project(a: dict) -> dict:
        out = {k: v for k, v in a.items() if not k.startswith("_")}
        r = owner.get(a["id"]) or {}
        if owner_routes_enabled and out.get("view") is not None:
            # Never publish a raw host URL as the view: the UX opens views same-origin through the gateway.
            out["view"] = {"url": r["view"]} if r.get("view") else None
        if r.get("staged_as") and not a.get('chats_view'):
            out.update({"id": r["staged_as"], "app_id": a["id"], "name": f"{out.get('name') or a['id']} (test)",
                        "staged": True})
        return out

    # write_registry already resolved these through the API. Do not eagerly reopen
    # the backend's 0600 file before considering that value (including an empty list).
    grants = reg.get('grants')
    if not isinstance(grants, list):
        grants_path = Path(os.environ.get('WIZARD_GRANTS_FILE', root.parent / 'wizard-grants.json'))
        grants = read_grants_file(grants_path)
        if grants is None:
            grants = old.get('grants', [])
    public = {**reg, "grants": grants, "apps": [project(a) for a in reg["apps"]]}
    try:
        tmp.write_text(json.dumps(public, indent=2) + "\n")
        tmp.replace(prev)
    finally:
        tmp.unlink(missing_ok=True)
    return prev


def collisions(reg: dict, multi: set[str] | None = None) -> list[str]:
    """Slots filled by more than one app. A `multi` slot (defaults.json) holds one app per provider by design,
    e.g. `ai-connection` (Claude, ChatGPT, ...), so several apps there are not a collision."""
    if multi is None:
        from . import slots as _slots
        multi = _slots.multi_slots()
    return [f"slot '{s}' has {len(v['candidates'])} apps ({', '.join(v['candidates'])}); default {v['default']}"
            for s, v in reg.get("slots", {}).items() if len(v["candidates"]) > 1 and s not in multi]


def slot_choices(reg: dict, multi: set[str] | None = None) -> list[tuple[str, bool, str]]:
    """Doctor rows for single-app slots that several installed apps provide. That is a supported state, not a fault:
    the owner installs an alternative before removing the default (`slots.blocks_uninstall`, Store Remove), and the
    saved `slots.<s>.default` names the active one (kept across registry rewrites; network and Notifications follow
    it). Only a choice that names no installed provider is broken."""
    if multi is None:
        from . import slots as _slots
        multi = _slots.multi_slots()
    out = []
    for s, v in sorted((reg.get("slots") or {}).items()):
        cands = list(v.get("candidates") or []) if isinstance(v, dict) else []
        if len(cands) < 2 or s in multi:
            continue
        active = v.get("default")
        others = ", ".join(x for x in cands if x != active)
        out.append((f"slot '{s}': active app is chosen", active in cands,
                    f"{active} (also installed: {others}); switch in Apps or remove one in the Store" if active in cands
                    else f"saved choice {active!r} is not installed ({', '.join(cands)}): pick one in Apps"))
    return out
