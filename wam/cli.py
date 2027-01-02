"""wam: the Wizard App Manager command line.

The Wizard App Manager is Runtipi with its app store replaced by the Wizard App Index: browsing searches the index
live, and an app is downloaded only when it is opened, installed or updated. `wam` is its command line.

Every runtipi-cli command works as-is (passed straight through; app ids may drop the ":store" suffix):
  wam app start|stop|update|reset|uninstall|backup|restore|list-backups|delete-backup <app>
  wam app start-all|stop-all|available-updates      wam installed
  wam appstore add|list|remove|update               wam start|stop|restart|prepare|update|version|debug

Wizard additions:
  wam search [query]            search the index (apps.aiwizards.com)
  wam install <app>             install by id (plus the apps it `uses`), passwords generated + saved 0600
        [--set KEY=VALUE ...]   install-form values
        [--allow-host-access]   install an app that asks for host networking, networks it does not own,
                                privileged mode or the Docker socket (also: wam app update <id> --allow-host-access)
  wam uninstall <id>            remove; its data and backups stay, so installing it again brings them back
        [--delete-data]         also delete its data
  wam apps [--json]             what is installed, with each app's MCP address (writes ~/.wizard-os/apps.json)
  wam slots [--json]            system app parking spots: which app fills each, which are empty
  wam bootstrap                 install the default app for every empty spot (skips spots with no default yet)
  wam links [--json] [--dry-run] put every installed app page on your Tailscale and print the links
  wam troubleshooter [--json] [--dry-run]  install/update the native Troubleshooter (/troubleshoot/, works when chat is down)
    [--report-only|--act]       the guardian repairs broken links by itself; --report-only keeps it to reporting
                                (saved, kept across updates); --act turns repairs back on
  wam setup-page [--json] [--dry-run]  install/update the first-run setup page the release pins (wizard-setup)
  wam agent-runtime [--json] [--dry-run]  install/update the agent runtime helper the Agent Service creates agents with
  wam fresh-apps              install the fresh-install apps due now (e.g. Messenger, every_box; WAM#1281)
  wam human-handoff [--ensure] [--json]  Human Handoff for the host agent (on for every host-agent box, wizard-os#775):
                                        status, or
                                install it (status with no flags)
  wam app-updates [--apply [ids]|--ask|--auto|--hold id]  new versions of installed apps (hourly when Automatic;
                                checked and rolled back on failure)
  wam agent-restart [wait [--minutes N]|now|cancel]  a waiting Agent Service restart (it waits for running chats):
                                chats still run past the limit, so wait longer, restart now or call it off
  wam doctor [--fix]            check the whole chain
  wam connections [--json]      what each app can reach (its declared connections), the gateway path, internet
                                access, and a live check of Docker's networks against the declarations
  wam network reconcile [--dry-run] [--json]   make the app networks match the declarations (idempotent)
  wam network off|on            rollback / redo app isolation (off: every app back on Runtipi's shared network)
  wam network allow|deny <app>  let one app keep host access / networks it does not own (the owner's call), or stop
  wam hermes status [--json]    host Hermes version vs the box's release pin
  wam hermes update [--json] [--dry-run] [--wait-quiet SECONDS]  explicit owner update, with backup and rollback
  wam maintain [run|setup|remove|history] [--os-security off|check|patch]
                                nightly system maintenance: OS security patches for any Linux (check by default;
                                patch installs fixes while quiet, never restarts or reboots), history in Health
  wam disk space [--json] [--check]  how full the disk is and what uses it; --check clears caches and tells the owner now
                                (by itself every few minutes while the switch wizard/disk-space is on, WAM#1887)
  wam alongside [--detect|--off] [--hermes-home DIR] [--shell-port N] [--share-history|--no-share-history]
                [--share-sessions|--no-share-sessions]
                                run next to this box's existing Hermes: it fills the agent spot (never migrated).
                                --share-history lets the shell read the Hermes home (titles, archive; exposes credentials)
                                --share-sessions shares only state.db read-only (helper status, titles, archive; no credentials)
  wam host-leftovers [--status|--keep|--put-back|--delete]  after --off: sets the old host Hermes aside, later
                                deletes it, and puts released host files back (docs/alongside-to-standard.md; every update runs it)
  wam serve                     HTTP API on 127.0.0.1:7790 (changes need the token in ~/.wizard-os/api-token);
                                the Connections view at /views/ (the other App Manager views run on the shell)
  wam backup export|verify|import|undo|activate|key|schedule|run|status
                                one encrypted file that backs up, restores or moves this Wizard (docs/BACKUP.md)
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import yaml

from . import alongside, host_leftovers, index, private, registry, session_mounts, slots, release_pins, update_backups
from .runtipi import Runtipi, RuntipiBusy, RuntipiError, read_env

STORE = "wizardapps"
STORE_NAME = "Wizard Apps"


class Config:
    def __init__(self) -> None:
        release_pins.load()  # reject malformed pins before creating state or contacting Runtipi
        self.home = registry.home()
        self.home.mkdir(parents=True, exist_ok=True)
        cfg_file = self.home / "app-manager.json"
        cfg = json.loads(cfg_file.read_text()) if cfg_file.is_file() else {}
        self.runtipi_root = Path(os.environ.get("RUNTIPI_ROOT", cfg.get("runtipi_root", Path.home() / "runtipi"))).expanduser()
        self.index = index.base(cfg)
        self.private_apps: dict[str, str] = {}
        pa = cfg.get("private_apps", {})
        if not isinstance(pa, dict):
            raise SystemExit("private_apps must be an object of app-id: owner/repo aliases")
        for k, v in pa.items():
            if not isinstance(k, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", k):
                raise SystemExit(f"invalid private_apps alias: {k!r}")
            # Accept the documented URL form, but never repair malformed identifiers.
            repo = v.removeprefix("https://github.com/") if isinstance(v, str) else ""
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[-1] in (".", ".."):
                raise SystemExit(f"private_apps[{k}] must be owner/repo or https://github.com/owner/repo")
            self.private_apps[k] = repo
        self.bind = os.environ.get("WAM_BIND", cfg.get("bind", "127.0.0.1"))
        self.port = int(os.environ.get("WAM_PORT", cfg.get("port", 7790)))
        self.update_backups = update_backups.settings(cfg)   # retention of the backups updates make
        self.secrets = self.home / "secrets"
        self.token_file = self.home / "api-token"

    def runtipi(self) -> Runtipi:
        rt = Runtipi.from_install(self.runtipi_root)
        if rt.ensure_operator(self.home / "runtipi-operator.json"):
            print(f"created an operator account; sign-in saved to {self.home / 'runtipi-operator.json'}", file=sys.stderr)
        return rt

    def host_ip(self) -> str:
        try:
            return read_env(self.runtipi_root / ".env").get("INTERNAL_IP") or "127.0.0.1"
        except Exception:  # noqa: BLE001
            return "127.0.0.1"

    def api_token(self) -> str:
        if not self.token_file.is_file():
            self.token_file.write_text(secrets.token_urlsafe(32) + "\n")
            self.token_file.chmod(0o600)
        return self.token_file.read_text().strip()


# ---------------------------------------------------------------- helpers

def store_ok(c: Config, s: dict | None) -> bool:
    """The App Manager treats the `wizardapps` store as the index whatever URL an old install left in it."""
    return bool(s) and bool(s.get("enabled"))


def ensure_store(c: Config, rt: Runtipi) -> None:
    """The Wizard store is the index itself (no git catalog): it must exist and be enabled."""
    from . import stock_runtipi
    if stock_runtipi.on(getattr(c, "home", None)):
        return ensure_stock_store(c, rt)
    s = {x.get("slug"): x for x in rt.stores()}.get(STORE)
    if store_ok(c, s):
        return
    if s:
        rt.req("PATCH", f"/marketplace/{STORE}", {"name": s.get("name") or STORE_NAME, "enabled": True})
        return
    # Runtipi derives the slug from the name, so create it as "wizardapps" (the slug every urn uses), then rename.
    # Earlier wam versions created it as "Wizard Apps" (slug wizard-apps); with that copy present the create is a
    # 409 (same URL), so remove only that known legacy slug. The API refuses deletion when apps exist
    # or this is the last store; let that failure stop migration rather than bypassing its safeguards.
    want = c.index.rstrip("/")
    for x in rt.stores():
        if x.get("slug") == "wizard-apps" and str(x.get("url") or "").rstrip("/") == want:
            rt.req("DELETE", "/marketplace/wizard-apps")
    rt.req("POST", "/marketplace/create", {"name": STORE, "url": c.index})
    rt.req("PATCH", f"/marketplace/{STORE}", {"name": STORE_NAME, "enabled": True})


def ensure_stock_store(c: Config, rt: Runtipi) -> None:
    """Stock Runtipi (wizard-os#822): `wizardapps` is a plain git store, the generated wizard-app-store branch
    (stock_runtipi.box_store_url). Runtipi derives the slug from the name, so it is created as "wizardapps" and
    renamed, as above. A `wizardapps` store pointing anywhere else (an App Index URL left by the fork) is refused
    by name: stock Runtipi can't read an index, and changing a store's URL is the owner's call."""
    from . import stock_runtipi
    url = stock_runtipi.box_store_url(getattr(c, "home", None))
    s = {x.get("slug"): x for x in rt.stores()}.get(STORE)
    if s and str(s.get("url") or "").rstrip("/") != url.rstrip("/"):
        raise SystemExit(f"the Wizard store ({STORE}) on this Runtipi reads {s.get('url')}, not the stock store {url}; "
                         f"remove it in Runtipi's App Store settings (no apps may use it) or set {stock_runtipi.STORE_ENV}")
    if s and s.get("enabled"):
        return
    if s:
        rt.req("PATCH", f"/marketplace/{STORE}", {"name": s.get("name") or STORE_NAME, "enabled": True})
        return
    rt.req("POST", "/marketplace/create", {"name": STORE, "url": url})
    rt.req("PATCH", f"/marketplace/{STORE}", {"name": STORE_NAME, "enabled": True})
    rt.pull()


def stock_record(c: Config, ref: str) -> dict:
    """resolve_any on a stock box: the app's record comes from the git store Runtipi holds, never the App Index.
    An app missing from the local copy gets one store pull (a newer store may list it) before it is refused."""
    from . import stock_runtipi
    rt = c.runtipi()
    ensure_stock_store(c, rt)

    def find() -> dict:
        if "/" not in ref:
            return stock_runtipi.record(c.runtipi_root, STORE, ref)
        want = ref.strip("/").removeprefix("https://github.com/").lower()
        apps = c.runtipi_root / "repos" / STORE / "apps"
        for d in sorted(apps.iterdir()) if apps.is_dir() else []:
            try:
                if str(json.loads((d / ".wizard-source").read_text()).get("repo") or "").lower() == want:
                    return stock_runtipi.record(c.runtipi_root, STORE, d.name)
            except (OSError, ValueError, AttributeError):
                continue
        raise stock_runtipi.NotInStore(f"no app from {ref} in the Wizard store ({STORE})")

    try:
        return find()
    except stock_runtipi.NotInStore:
        pass
    try:
        rt.pull()
        return find()
    except stock_runtipi.NotInStore as e:
        raise index.IndexError_(f"{e}; this box installs only apps in the Wizard store "
                                f"({stock_runtipi.box_store_url(getattr(c, 'home', None))})") from None


def read_grants(c: Config, rt) -> list:
    """Approved app grants for the registry. The App Manager writes state/wizard-grants.json 0600 as root, and
    since automatic grants (#211) it exists on every fresh box, so the host CLI user usually cannot open it
    (0.3.42 fresh install: PermissionError aborted `wam apps` and `wam bootstrap`). Read the file when we can,
    else ask the App Manager API (the same source `wam grants list` uses), else keep the grants already
    mirrored in apps.json rather than fail the registry write."""
    grants = registry.read_grants_file(c.runtipi_root / 'state' / 'wizard-grants.json')
    if grants is not None:
        return grants
    try:
        got = rt.req("GET", "/apps/wizard/grants")
        if isinstance(got, list):
            return got
    except Exception:
        pass
    try:
        cur = json.loads((c.home / "apps.json").read_text())
        return cur.get("grants", []) if isinstance(cur.get("grants"), list) else []
    except (OSError, ValueError):
        return []


_REGISTRY_WARNED: set[str] = set()   # each unreadable-app warning is printed once per process


def write_registry(c: Config, rt: Runtipi | None = None) -> dict:
    rt = rt or c.runtipi()
    reg = registry.build(rt.installed(), STORE, c.host_ip(), c.runtipi_root,
                                     owner_proof_enabled=_owner_proof_enabled(c.home))
    for w in reg.get("warnings") or []:   # an app this user can't read is left as it is, never fails the rest (#1053)
        if w not in _REGISTRY_WARNED:
            _REGISTRY_WARNED.add(w)
            print(f"WARNING: {w}", file=sys.stderr, flush=True)
    reg['grants'] = read_grants(c, rt)
    ext = alongside.external_slots(c.home)
    try:   # wizard-agent-service#463: a healthy host Wizard Voice Service fills Voice/Transcription
        from . import host_services
        ext = {**host_services.external_slots(reg), **ext}
    except Exception:  # noqa: BLE001 - never fail the registry for it
        pass
    if ext:
        reg["external"] = ext   # spots filled from outside Runtipi (alongside mode: the host's own Hermes)
    from . import links
    links.apply_to_registry(reg, c.home)   # published apps open at their private-network address, not loopback
    try:   # the Connections view: declared connections + a live check of Docker's networks (wam/network.py)
        from . import network
        reg["connections"] = network.report(c, rt)
    except Exception as e:  # noqa: BLE001 - never fail the registry for it
        reg["connections"] = {"schema": 1, "error": str(e)[:200]}
    registry.write(reg, c.home)
    slots.merge_into_registry(reg)
    registry.write(reg, c.home)   # second write adds `parking` (every spot, filled or not)
    share_registry(c)
    from . import gateway_keys   # #387: the gateway's grant keys (always on)
    gateway_keys.sync_if_on(c, reg)
    from . import inbox_tokens   # #804: each agent-inbox app holds its own Agent Service app token
    inbox_tokens.sync_registry(c, rt, reg)
    # Return the exact owner-route projection we persisted, including staged view IDs.
    # Internal _skill_src remains available for both copy passes, never in API/CLI output.
    return json.loads((c.home / "apps.json").read_text())


def share_registry(c: Config) -> bool:
    """Give app containers (the Wizard shell) a read-only copy of apps.json + skills, never secrets or tokens, in
    Runtipi's app-data, where an app's compose mounts it: ${ROOT_FOLDER_HOST}/app-data/wizard-os (same as wam on stock)."""
    import shutil
    shared = c.runtipi_root / "app-data" / "wizard-os"
    try:
        shared.mkdir(parents=True, exist_ok=True)
        # The share holds no secrets and is read by app containers running as other users, so its
        # modes are explicit: a caller's restrictive umask (0600 apps.json) must not hide every app
        # from the Agent Service. The owner's own ~/.wizard-os copy keeps whatever mode it has.
        os.chmod(shared, 0o755)
        tmp = shared / "apps.json.tmp"
        shutil.copyfile(c.home / "apps.json", tmp)
        os.chmod(tmp, 0o644)
        tmp.replace(shared / "apps.json")
        if (c.home / "skills").is_dir():
            shutil.rmtree(shared / "skills", ignore_errors=True)
            # Links stay links (never copied as their target's contents) and are never chmod-ed,
            # so widening modes can only ever touch the regular skill files WAM itself wrote.
            shutil.copytree(c.home / "skills", shared / "skills", symlinks=True, copy_function=shutil.copyfile)
            for dirpath, dirnames, filenames in os.walk(shared / "skills"):
                os.chmod(dirpath, 0o755)
                for name in filenames:
                    f = os.path.join(dirpath, name)
                    if not os.path.islink(f):
                        os.chmod(f, 0o644)
        from .view_share import publish
        from . import chats_views
        chats_reg = json.loads((c.home / 'apps.json').read_text())
        for app in chats_reg.get('apps', []):
            view = app.get('chats_view')
            if view:
                app['_chats_src'] = str(c.home / 'chats-views' / app['id'] / (view['sha256'] + '.js'))
        chats_views.publish(chats_reg, shared)
        for metadata in (c.home / "views").glob("*/view.json"):
            if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", metadata.parent.name):
                publish(metadata.parent.name, c.home, shared)
        return True
    except OSError as e:
        print(f"note: could not share apps.json at {shared} ({e}); apps in containers won't see it", file=sys.stderr)
        return False


def installed_ids(rt: Runtipi) -> set[str]:
    out = set()
    for r in rt.installed():
        name, _, st = (((r.get("info") or {}).get("urn")) or "").partition(":")
        if st == STORE:
            out.add(name)
    return out


def shared_value(c: Config, var: str, uses: list[str]) -> str | None:
    """A secret this app shares with an app it uses, e.g. the shell's WIZARD_HERMES_API_KEY is hermes-agent's
    HERMES_API_KEY: same name, or same name without a WIZARD_ prefix, in that app's Runtipi app.env."""
    from .runtipi import read_env
    if getattr(c, "home", None) and (v := alongside.shared_secret(c.home, var)):
        return v
    if var.startswith('HERMES_DASHBOARD_BASIC_AUTH_'):
        # Connection recipes declare this shared dashboard input even without a `uses` edge.
        # Reuse an existing host login on alongside boxes; never rotate it for an app update.
        from . import host_dashboard
        if getattr(c, 'home', None) and alongside.load(c.home):
            if value := host_dashboard.read_env(host_dashboard.env_path(c.home)).get(var):
                return value
        uses = list(dict.fromkeys([*uses, 'hermes-agent']))
    for dep in uses:
        envp = c.runtipi_root / "app-data" / STORE / dep / "app.env"
        if not envp.is_file():   # not installed (or, alongside, filled by the host)
            continue
        env = read_env(envp)
        for k in (var, var.removeprefix("WIZARD_")):
            if env.get(k):
                return env[k]
    return None


def shell_origins(c: Config) -> set[str]:
    """Existing private HTTPS shell mounts, never inferred from a request Origin."""
    from . import links, store_install
    from .root_origin import browser_origin
    try:
        host = json.loads((c.home / "links.json").read_text()).get("host") or ""
        port = int(((alongside.load(c.home) or {}).get("shell") or {}).get("port") or 0)
        config = links.serve_status()
        origins = store_install.served_origins(host)
        # Also support CLI-only boxes without the Store listener mount.
        for authority, site in config.get("Web", {}).items():
            if authority.rsplit(":", 1)[0] == host and port and site.get("Handlers", {}).get("/", {}).get("Proxy") == f"http://127.0.0.1:{port}":
                origins.add(browser_origin(authority))
        return origins - {browser_origin(a) for a, on in (config.get("AllowFunnel") or {}).items() if on}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return set()


def is_origin_list(f: dict) -> bool:
    """A required list of trusted browser origins with no real default, e.g. `X_ALLOWED_ORIGINS` (url) or Wisdom's
    `WISDOM_ORIGINS` (text, default ''). Runtipi takes an empty default as the value, so the app would start
    trusting no Wizard origin and answer 'Unknown host' inside the shell."""
    var = str(f.get("env_variable") or "")
    return f.get("type") in ("url", "text") and var.endswith("_ORIGINS") and f.get("default", "") == ""


def build_form(c: Config, app_id: str, info: dict, given: dict[str, str], uses: list[str] | None = None) -> tuple[dict, list[str]]:
    """Defaults and `random` fields are left to the App Manager. Required passwords the owner didn't give are
    generated and saved 0600 in ~/.wizard-os/secrets/<id>.json (never printed). Ports stay box-only: the app's
    compose publishes on 127.0.0.1, so openPort/exposed stay off."""
    form: dict = {"openPort": False, "exposed": False, "exposedLocal": False}
    saved: dict = {}
    previous: dict = {}
    missing: list[str] = []
    for f in info.get("form_fields") or []:
        var = f.get("env_variable")
        if not var or f.get("type") == "random":
            continue
        if var in given:
            form[var] = given[var]
        elif f.get("required") and (v := shared_value(c, var, uses or [])):
            form[var] = v
        elif f.get("required") and is_origin_list(f) and (origins := shell_origins(c)):
            # Origin-list configuration is distinct from arbitrary required URLs
            # (provider endpoints etc.). Only existing owner Serve mounts qualify.
            form[var] = ",".join(sorted(origins))
        elif "default" in f:
            continue
        elif f.get("required") and f.get("type") == "password":
            secret_file = c.secrets / f"{app_id}.json"
            previous = json.loads(secret_file.read_text()) if secret_file.is_file() else {}
            if previous.get(var):
                form[var] = previous[var]
            else:
                form[var] = saved[var] = secrets.token_urlsafe(max(24, int(f.get("min") or 16)))
        elif f.get("required"):
            missing.append(f"{var} ({f.get('label', '')}: {f.get('hint', '')})")
    if saved and not missing:   # incomplete form: nothing is used, so nothing generated is kept either
        c.secrets.mkdir(mode=0o700, exist_ok=True)
        p = c.secrets / f"{app_id}.json"
        p.write_text(json.dumps({**previous, **saved}, indent=2) + "\n")
        p.chmod(0o600)
        print(f"{app_id}: generated {', '.join(saved)}; saved to {p}", file=sys.stderr)
    return form, missing


# ---------------------------------------------------------------- commands

def install(c: Config, app_id: str, given: dict[str, str] | None = None, wait: bool = True, _seen: set | None = None,
            _split: bool = False, _record: dict | None = None, allow_host_access: bool = False,
            _form_base: dict | None = None) -> dict:
    """`_form_base`: saved App Manager settings that win over the built form (an app moving to a new id keeps its
    port, exposure flags and values; see app_rename)."""
    release_pins.load()  # also covers callers that supply their own Config
    _seen = _seen if _seen is not None else set()
    if app_id in _seen:
        return {"id": app_id, "status": "already handled"}
    _seen.add(app_id)
    rt = c.runtipi()
    rec = _record if _record is not None else resolve_any(c, app_id)
    app_id = rec["id"]
    ensure_store(c, rt)
    have = installed_ids(rt)
    if _record is None and app_id not in have:
        drop_stale_selection(c, app_id, (rec.get("install") or {}).get("commit") or rec.get("commit") or "")
    external_apps = {d.get("app") for s_, d in slots.load_defaults().items() if s_ in alongside.external_slots(c.home)}
    defaults = slots.load_defaults()
    for dep in rec.get("uses") or []:
        # `uses` may name a parking spot (e.g. agent-service) rather than an app: install the spot's default app,
        # unless an installed app already provides that spot.
        if dep in defaults:
            spot = dep
            reg = write_registry(c, rt)
            providers = slots.providers(reg).get(spot) or []
            # A host service filling the spot (wizard-agent-service#463: the host Wizard Voice Service) counts too.
            host = ((reg.get("external") or {}).get(spot) or {}).get("host_service") is True
            if providers or host or spot in alongside.external_slots(c.home):
                continue
            dep = (defaults[spot] or {}).get("app") or dep
        if dep in have or dep in _seen:
            continue
        if dep in external_apps:   # alongside mode: the host's own Hermes fills this spot
            print(f"skipping dependency {dep}: its spot is filled by the host (alongside mode)", file=sys.stderr)
            continue
        capable = capability_providers(c, dep)
        if capable is not None:
            # `uses` may also name a capability other apps declare in `provides:` (wizard-mail#38: mail-calendar,
            # served by wizard-google and wizard-microsoft). It is not an app: covered when a provider is installed
            # or is itself named in `uses` (installed by its own id); otherwise say which apps can provide it.
            if not any(p in have or p in _seen or p in (rec.get("uses") or []) for p in capable):
                print(f"note: {app_id} can use '{dep}' from {', '.join(capable)}; none is installed "
                      f"(install one with `wam install <app>` when you want it)", file=sys.stderr)
            continue
        try:
            print(f"installing dependency {dep}", file=sys.stderr)
            install(c, dep, None, wait, _seen)
        except (index.IndexError_, SystemExit, RuntimeError, RuntipiError) as e:
            print(f"note: dependency {dep} not installed ({e}); {app_id} may need it", file=sys.stderr)
    urn = f"{app_id}:{STORE}"
    if app_id in installed_ids(rt):
        return {"id": app_id, "urn": urn, "status": "already installed", "hint": f"wam app update {app_id}"}
    if app_id == "hermes-agent" and not alongside.load(c.home):
        from .builder_bundle import fresh
        fresh(c, app_id, STORE)
    info = (rt.app(urn) or {}).get("info") or {}   # the App Manager fetches and checks this one app now
    if not info:
        raise SystemExit(f"{app_id}: the App Manager could not fetch it from the index (see its logs)")
    host = host_access_risks(c, app_id, "any", given)
    from . import host_access_gate as _gate, network as _network
    # With grants enabled, accepting host access is an owner-device action: `allow_host_access` alone accepts
    # nothing, so neither the flag nor any in-process caller (the Agent Service installs through this function) can.
    # an allowance already on file never opens an INSTALL: that list is a plain file, and a reinstall is a new
    # recipe the owner has not looked at. (It is still honoured at start-time enforcement for apps already running.)
    gated = _gate.enabled(c.home)
    needs_owner = gated and bool(host)
    if not gated and host and not allow_host_access and app_id not in _network.host_access_allowed(c.home):
        raise SystemExit(f"REFUSED: {app_id} asks for access that escapes app isolation:\n  - " + "\n  - ".join(host) +
                         f"\nIt could reach every app and the server itself. Install it only if you trust it completely:\n"
                         f"  wam install {app_id} --allow-host-access")
    rh = recipe_hash(c, app_id, "any", given) if needs_owner else ""
    if needs_owner and not _gate.valid(c.home, app_id, host, "install", rh):
        raise SystemExit(_gate.refusal(app_id, host))
    if host:
        label = "owner allowed" if gated else "owner flag"
        print(f"WARNING: {app_id} is installed WITH HOST ACCESS ({label}): " + "; ".join(host), file=sys.stderr)
        if needs_owner:
            if not _gate.consume(c.home, app_id, host, "install", rh):
                raise SystemExit(_gate.refusal(app_id, host))
            # the App Manager enforces the same allowance at every start (user-config/wizard-app-networks.json)
        _network.set_host_access_allowed(c.home, app_id, True)
    form, missing = build_form(c, app_id, info, given or {}, uses=rec.get("uses") or [])
    if _form_base:
        form = {**form, **_form_base}
    role = alongside_role(rec, app_id)
    if role in ("service", "shell") and alongside.LEGACY_BUNDLE in have and not _split:
        raise SystemExit(f"this box runs the {alongside.LEGACY_BUNDLE} bundle (the shell and the Agent Service in one). "
                         f"Split it with `wam shell-split` (stops the bundle, copies its state, installs both apps); "
                         f"installing {app_id} beside it would start a second Agent Service")
    try:   # #1672: Runtipi's user-config/<store> is root-owned on owner boxes; make the app's own folder wam's first
        from .gateway_keys import user_config_dir
        user_config_dir(c.runtipi_root, app_id, STORE)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"note: {app_id} has no user-config folder yet ({str(e)[:160]})", file=sys.stderr)
    if (al := alongside.load(c.home)) and role:
        alongside.write_shell_override(c.runtipi_root, STORE, app_id, c.home, role)
        # Alongside is configured before bootstrap creates this app. Prepare upload storage here too,
        # not only in `wam alongside`'s already-installed-app loop.
        if role != "shell":
            alongside.adopt_media(c.runtipi_root, _app_image(c, alongside.load(c.home) or al, app_id), alongside.container_user(al["agent"]))
        # fixed loopback ports: the agent's `wizard` MCP entry names the shell's; the shell names the service's
        form["port"] = alongside.service_port(al) if role == "service" else int(al["shell"]["port"])
    from . import release_image as _ri   # #1665: a stock box runs the release's shell/Agent Service image
    _ri.sync_app(c.home, c.runtipi_root, STORE, app_id)
    if role and not al:   # wizard-os#133: the shell token block, only when the box switched the boundary on
        from . import browser_boundary as _bb
        _bb.sync_app(c.home, c.runtipi_root, STORE, app_id)
    if role in ("service", "bundle") and not al:   # WAM#759: the installer's WIZARD_PRIVATE_FIRST, only when one was given
        from . import private_first as _pf
        _pf.sync_app(c.home, c.runtipi_root, STORE, app_id)
        from . import agent_runtime as _ar   # wizard-agent-service#582: keep the runtime helper's socket block
        _ar.sync_app(None, c.runtipi_root, STORE, app_id, wizard_home=c.home)
    from . import store_move
    # The same app from another App Store (e.g. `wizard-chatgpt:core`): it moves over right before the install (its
    # port, settings and data), so the owner keeps a sign-in and nothing runs twice (chatgpt-connection#22).
    try:
        moved = store_move.plan(rt, app_id, STORE)
    except store_move.MoveError as e:
        raise SystemExit(f"{app_id} not installed: {e}") from None
    form = store_move.form_with(moved, form)
    if moved:   # a required setting the old copy already has is not missing
        missing = [m for m in missing if not str(form.get(m.split(" ", 1)[0], "")).strip()]
    if "port" not in form:
        # The recipe's default port may already be taken on this box (e.g. two test apps both default to 8799):
        # Runtipi then fails `compose up` with "port is already allocated". Pick the next free one instead.
        # Dependencies can be installed before the shell/service starts listening. Reserve their
        # recorded ports as well as live listeners, or a dependency can steal the host bridge port.
        reserved = {int((al.get(part) or {}).get("port") or 0) for part in ("shell", "service")} if al else set()
        want = int(info.get("port") or 0)
        if want and (want in reserved or not port_free(want)):
            form["port"] = free_port(want + 1, avoid=reserved)
            print(f"note: port {want} is in use or reserved; {app_id} gets {form['port']}", file=sys.stderr)
    trust_env = trusted_origin_env(c, app_id, int(form.get("port") or info.get("port") or 0))
    if trust_env:
        write_user_env(c.runtipi_root, app_id, trust_env)
    from . import inbox_tokens   # #804: the app starts with its agent inbox token (user-config app.env)
    inbox_tokens.before_start(c, app_id, prefer="store")
    if al:   # e.g. Claude or an agent app: it must hold the host Hermes' own Claude Code sign-in, not a second one
        link_claude_login(c, app_id, rec.get("provides") or [])
    if missing:
        raise SystemExit(f"{app_id} needs: " + "; ".join(missing) + f"\n  e.g. wam install {app_id} --set KEY=VALUE")
    # The app's networks exist and its override is written before its first start, so it never joins the shared
    # network; the apps it connects to join their new link live.
    net_pre = network_step(c, rt, extra={app_id}, restart=False)
    from . import network as _network
    if _network.enabled(c.home) and (net_pre or {}).get("errors") and not (net_pre or {}).get("unavailable"):
        network_step(c, rt)   # undo what was planned for it
        raise SystemExit(f"{app_id} not installed: its isolated networks could not be prepared, so it would start on the "
                         f"shared network ({'; '.join(net_pre['errors'])[:300]}). Fix that and retry "
                         f"(`wam network reconcile`), or turn isolation off with `wam network off`")
    _keep_back(app_id)   # data an uninstall left aside (#1137) is in place before Runtipi looks for it
    if moved:
        try:
            store_move.apply(rt, moved, STORE, free_port=free_port,
                             log=lambda m: print(f"{app_id}: {m}", file=sys.stderr))
        except store_move.MoveError as e:
            network_step(c, rt)   # nothing was installed: drop the networks/override planned for it
            raise SystemExit(f"{app_id} not installed: {e}") from None
        print(f"{app_id}: moving from {moved['from']} (stopped; its data stays there too)", file=sys.stderr)
    try:
        rt.install(urn, form)
    except BaseException:
        network_step(c, rt)   # the install didn't happen: drop the networks/override planned for it
        if moved:
            store_move.undo(rt, moved)
        raise
    if role == "service" and alongside.load(c.home):
        alongside.set_service_active(c.home, True)   # the agent's gateway now lives on the Agent Service
    # A failed install (e.g. an image that can't be pulled) deletes the app record, so "missing" means failed:
    # stop waiting then instead of polling for the full timeout.
    # A move from another store always waits, as long as the App Manager may take (a slow pull): a failure must put
    # the old copy back.
    status = rt.wait_status(urn, {"running", "stopped", "missing"}, *((update_wait_s(c),) if moved else ())) \
        if wait or moved else "installing"
    if moved and status not in ("running", "stopped", "missing"):
        print(f"note: {app_id} is still {status}; {moved['from']} stays stopped and parked. If the install fails, "
              f"start it again with `wam app start` after giving it back its port", file=sys.stderr)
    if status == "missing":
        network_step(c, rt)   # the App Manager removed it: drop its planned networks, links and override block
        if moved:
            store_move.undo(rt, moved)
        # apps.json may hold a snapshot taken while it was installing (status "installing"); without a rewrite the
        # sidebar shows "Installing…" for an app that is gone until something else rewrites it (#1275).
        try:
            write_registry(c, rt)
        except Exception as e:  # noqa: BLE001 - the failure below is what the owner needs to hear
            print(f"note: apps.json not refreshed after the failed install ({str(e)[:120]})", file=sys.stderr)
        reason = install_failure_reason(urn)
        raise SystemExit(f"{app_id}: install failed" + (f": {reason}" if reason else "") +
                         " (the App Manager removed it; see `docker logs runtipi`)")
    net_post = network_step(c, rt)
    reg = write_registry(c, rt)
    if status == "running" and alongside.load(c.home) and app_id in host_dashboard_consumers(c, {app_id}):
        try:   # e.g. ChatGPT: its sign-in runs through the agent's dashboard, which alongside lives on the host
            # Only the app being installed: other apps' app.env stays as the owner has it (chatgpt-connection#22).
            dash = host_dashboard_cmd(c, rt, only={app_id})
            if app_id in (dash.get("changed_apps") or []):
                rt.update(urn, perform_backup=False)   # restart it with the dashboard address and login
                rt.wait_status(urn, {"running", "stopped", "missing"})
        except Exception as e:  # noqa: BLE001 - never fail the install for it
            print(f"note: host dashboard not set up ({str(e)[:120]}); run `wam alongside`", file=sys.stderr)
    if app_id in ("hermes-agent", "wizard-agent-service") and status == "running" and not alongside.load(c.home) \
            and {"hermes-agent", "wizard-agent-service"} <= {a["id"] for a in reg["apps"]}:
        try:   # fresh mode: the agent app gets the `wizard` gateway and pointer skills (alongside: `wizard link`)
            from .agent_link import link as agent_link
            plugin_note(agent_link(c, STORE))
        except Exception as e:  # noqa: BLE001 - never fail the install for it; doctor/agent-link repair it
            print(f"note: agent not linked to the app gateway ({str(e)[:160]}); run `wam agent-link`", file=sys.stderr)
    if app_id in ("hermes-agent", "wizard-claude") and status == "running" and not alongside.load(c.home):
        try:   # fresh mode: the agent reads the Claude app's sign-in (the shared Claude Code login) once both are in
            approve_default_shares(c, rt)
        except Exception as e:  # noqa: BLE001 - never fail the install for it; the owner can approve it in Connections
            print(f"note: Claude sign-in not shared with the agent yet ({str(e)[:160]})", file=sys.stderr)
    if role == "shell" and status == "running":
        try:   # alongside and fresh: the Store data adapter follows the installed shell's commit
            store_data_cmd(c)
        except Exception as e:  # noqa: BLE001 - the Store window is optional; never fail the shell install for it
            print(f"note: App Store data not set up ({str(e)[:120]}); run `wam store-data`", file=sys.stderr)
    entry = next((a for a in reg["apps"] if a["id"] == app_id), {})
    sealed = boundary_after_app(c, app_id) if status == "running" else None   # WAM#1043
    return {"id": app_id, "urn": urn, "status": status, "commit": (entry.get("commit") or "")[:12], "from": rec["repo"],
            **({"browser_boundary": sealed} if sealed else {}),
            "open": (entry.get("view") or {}).get("url"), "mcp": (entry.get("mcp") or {}).get("url"),
            "installed": [a["id"] for a in reg["apps"]], **({"private": True} if rec.get("private") else {}),
            "networks": _net_brief({k: (net_pre or {}).get(k, []) + (net_post or {}).get(k, [])
                                    for k in ("created", "removed", "restarted", "pending_restart", "errors")})}


def _owner_proof_enabled(home: Path) -> bool:
    from . import owner_proof
    return owner_proof.enabled(home)


def _recipe_text(c: Config, app_id: str, where: str = "any") -> str | None:
    store_copy = c.runtipi_root / "repos" / STORE / "apps" / app_id / "docker-compose.yml"
    installed = c.runtipi_root / "apps" / STORE / app_id / "docker-compose.yml"
    for comp in {"any": (store_copy, installed), "store": (store_copy,), "installed": (installed,)}[where]:
        try:
            return comp.read_text()
        except OSError:
            continue
    return None


def host_access_risks(c: Config, app_id: str, where: str = "any", values: dict | None = None) -> list[str]:
    """What in the app's recipe escapes app isolation (network.host_access). where="any": the store copy the App
    Manager just fetched, else the installed copy; "store" / "installed": only that copy. wam's own alongside overrides
    are not recipes and never count. An app's own release folder (read-only) and an agent app's own agent folder are not host access."""
    from . import network
    text = _recipe_text(c, app_id, where)
    from . import host_access_gate
    if text is None:
        return []
    if host_access_gate.enabled(c.home):
        return network.owner_host_access(text, app_id, STORE, runtipi_root=c.runtipi_root, values=values)
    return network.host_access(text, app_id, STORE)


def recipe_hash(c: Config, app_id: str, where: str = "any", values: dict | None = None) -> str:
    """What a host-access grant is bound to: the recipe the risks were read from."""
    import hashlib
    from . import network
    text = network.substitute(_recipe_text(c, app_id, where) or "", values)
    return hashlib.sha256(text.encode()).hexdigest()


def network_step(c: Config, rt: Runtipi | None = None, extra=(), restart: bool = True, fresh=(),
                 restart_fn=None) -> dict | None:
    """Reconcile the app networks after a lifecycle change. Never fails the change itself: a problem is reported
    (and `wam network reconcile` / `wam doctor` repeat it)."""
    from . import network
    try:
        return network.reconcile(c, rt, extra=extra, restart=restart, fresh=fresh,
                                 restart_fn=restart_fn or (lambda a: app_lifecycle(c, "restart", a)))
    except Exception as e:  # noqa: BLE001
        print(f"note: app networks not reconciled ({str(e)[:200]}); run `wam network reconcile`", file=sys.stderr)
        return {"errors": [str(e)[:200]]}


WATCH_RESTART_GAP = 600


def start_network_watch(c: Config) -> None:
    """`wam serve`: reconcile the app networks after every Wizard app start, whatever started it (the App Store
    views and Runtipi's own UI install and update through the App Manager API directly, not through wam)."""
    if os.environ.get("WAM_NETWORK_WATCH", "1").strip().lower() in ("0", "false", "off", "no"):
        return
    import threading
    from . import network, restore_lock
    last: dict[str, float] = {}

    def restart_once(app_id: str) -> dict:
        # The watcher reconciles after every start, and a restart is a start: never restart the same app again
        # within 10 minutes, so a reconcile that can't converge can never become a restart loop.
        if time.time() - last.get(app_id, 0) < WATCH_RESTART_GAP:
            return {"error": f"not restarted again within {WATCH_RESTART_GAP}s (run `wam network reconcile`)"}
        last[app_id] = time.time()
        return app_lifecycle(c, "restart", app_id)

    def step(restart: bool) -> None:
        # while a backup import or undo swaps app data: wait for it, then reconcile (#1846)
        with restore_lock.no_restore(getattr(c, "runtipi_root", None)):
            reconcile(restart)

    def reconcile(restart: bool) -> None:
        res = network_step(c, restart=restart, restart_fn=restart_once) or {}
        if any(res.get(k) for k in ("created", "removed", "overrides", "connected", "disconnected", "restarted")):
            try:
                write_registry(c)
            except Exception as e:  # noqa: BLE001
                print(f"note: registry not refreshed after a network change ({str(e)[:160]})", file=sys.stderr)
        if res.get("errors"):
            print(f"app networks: {'; '.join(res['errors'])[:400]}", file=sys.stderr, flush=True)

    threading.Thread(target=network.watch, args=(step,), name="wam-network-watch", daemon=True).start()
    print("app networks: reconciling after every Wizard app start", flush=True)


def start_connections_watch(c: Config) -> None:
    """`wam serve`: the owner's connection decisions in the Connections view (Disconnect / Reconnect, Approve / Deny,
    Sensitive) and the App Manager's automatic approvals take effect within seconds, live, without restarts; the
    App Manager's notices go to the owner's Notifications app (wam/connections.py)."""
    if any(os.environ.get(k, "1").strip().lower() in ("0", "false", "off", "no")
           for k in ("WAM_NETWORK_WATCH", "WAM_CONNECTIONS_WATCH")):
        return
    from . import connections

    def apply() -> bool:
        res = network_step(c, restart=False) or {}
        if res.get("errors"):
            print(f"app networks: {'; '.join(res['errors'])[:400]}", file=sys.stderr, flush=True)
        # Docker unavailable, the reconcile raised, or a Docker operation failed: the watcher retries (with backoff)
        return not (res.get("unavailable") or "enabled" not in res or res.get("errors"))
    connections.start(c, apply, lambda: write_registry(c))


def _net_brief(res: dict | None) -> dict:
    if not res:
        return {}
    return {k: res[k] for k in ("created", "removed", "restarted", "pending_restart", "errors") if res.get(k)}


def drop_stale_selection(c: Config, app_id: str, commit: str = "") -> bool:
    """A Store Get pins its exact release in the store copy (`.wizard-selection`) and the App Manager then never
    looks at the index again for that app. When that install failed, the pin outlives it and every later install
    replays the broken release, even after the publisher fixed it. Only a pin for an app that is NOT installed,
    and (when known) for another commit than the one being installed now, is removed; the App Manager then
    fetches the current release."""
    pin = c.runtipi_root / "repos" / STORE / "apps" / app_id / ".wizard-selection"
    try:
        old = json.loads(pin.read_text()).get("commit")
    except (OSError, ValueError):
        return False
    if commit and old == commit:
        return False
    from . import recipe_dir
    recipe_dir.drop_file(pin.parent, pin.name)
    print(f"{app_id}: dropped the pin to {str(old)[:12]} left by an earlier install that did not finish", file=sys.stderr)
    return True


def shell_address(c: Config) -> tuple[str, int]:
    """(the box's tailnet name or "", the shell's local port or 0), on an alongside and on a fresh box."""
    if al := alongside.load(c.home):
        port = int((al.get("shell") or {}).get("port") or 0)
    else:
        from . import store_data
        try:
            reg = json.loads((c.home / "apps.json").read_text())
        except (OSError, ValueError):
            reg = {}
        port = store_data.fresh_ports(reg)[0]
    try:
        host = json.loads((c.home / "links.json").read_text()).get("host") or ""
    except (OSError, ValueError):
        host = ""
    if not host:   # #708: links.json can say "missing" while the tailnet is up; ask Tailscale itself
        try:
            from . import links
            host = links.tailnet().get("host") or ""
        except Exception:  # noqa: BLE001 - no Tailscale answer: no derived hosts, as before
            host = ""
    return host, port


def trusted_origin_env(c: Config, app_id: str, app_port: int | None = None) -> dict[str, str]:
    """Apps built with the Wizard builder answer only hosts/origins they are told to trust
    (WIZARD_TRUSTED_HOSTS / WIZARD_TRUSTED_ORIGINS). With Tailscale, trust the shell's tailnet origin so the app
    opens inside Wizard instead of answering 'untrusted_host_or_site'. A fresh box (Runtipi shell, no alongside.json)
    takes the shell port from apps.json and also trusts the app's own private address, `https://<box>:<app port>`,
    which is where `wam links` publishes it there (alongside boxes route such apps under the shell origin)."""
    # Before install the recipe is only in Runtipi's store copy (repos/), after it also in apps/.
    text = ""
    for comp in (c.runtipi_root / "repos" / STORE / "apps" / app_id / "docker-compose.yml",
                 c.runtipi_root / "apps" / STORE / app_id / "docker-compose.yml"):
        try:
            text = comp.read_text()
            break
        except OSError:
            continue
    if "WIZARD_TRUSTED_HOSTS" not in text:
        return {}
    host, port = shell_address(c)
    own = 0
    if not alongside.load(c.home):
        own = int(app_port or 0) if app_port and 0 < int(app_port) < 65536 and int(app_port) != port else 0
    hosts, origins = [], []
    if host and re.fullmatch(r"[A-Za-z0-9.-]+", host):
        # #1584: no shell port found (no Runtipi shell in apps.json, no alongside.json, e.g. a Hermes agent box):
        # still trust the tailnet name and the shell's Serve ports below, instead of nothing.
        at = f"{host}:{port}" if port and port != 443 else host   # WAM#1923: a browser never names port 443
        hosts, origins = list(dict.fromkeys([at, host])), [f"https://{at}"]
        # Every owner-configured alias of the shell (another tailnet HTTPS port fronting the same shell) opens apps
        # too; trusting only the first one answers 403 inside the others.
        try:
            from . import links
            aliases = [p for p in links.gateway_shell_ports(links.serve_status(), host, port) if p and p != port]
        except Exception:
            aliases = []
        for p in aliases:
            name = f"{host}:{p}" if p != 443 else host
            hosts += [name] if name not in hosts else []
            origins += [f"https://{name}"] if f"https://{name}" not in origins else []
        if own:
            hosts.insert(1, f"{host}:{own}")
            origins.append(f"https://{host}:{own}")
    from . import store_install
    for o in sorted(store_install.gateway_origins(c.home)):   # the box's own base_url and aliases (settings.json)
        if o not in origins:
            origins.append(o)
        if (name := o.removeprefix("https://")) not in hosts:
            hosts.append(name)
    # #1584: the app always trusts its own addresses, as the shell, the Agent Service and box tools reach it: its
    # loopback port and its Compose service name on the app network. They grant nothing: whatever reaches them
    # already reaches the app. Before a Tailscale sign-in (try-wizard#409) or on a box whose address isn't known,
    # an empty list made it answer 403 "Unknown host." to every request; the tailnet names join on the next update.
    hosts += [h for h in own_addresses(text, app_port) if h not in hosts]
    if not hosts:
        return {}
    if app_port and 0 < int(app_port) < 65536:
        origins += [o for o in (f"http://127.0.0.1:{app_port}", f"http://localhost:{app_port}") if o not in origins]
    env = {"WIZARD_TRUSTED_HOSTS": ",".join(hosts), "WIZARD_TRUSTED_ORIGINS": ",".join(origins)}
    # Cloudflare and other owner-login recipes need the box owner's tailnet identity.
    if "WIZARD_OWNER_LOGINS" in text:
        owner = store_install.owner_login()
        if owner:
            env["WIZARD_OWNER_LOGINS"] = owner
    return env


def own_addresses(compose_text: str, app_port: int | None) -> list[str]:
    """The hosts an app is reached by on this box itself (#1584): `127.0.0.1:<port>` and `localhost:<port>` for its
    published loopback port, and `<service>:<internal port>` for its main Compose service on the app network."""
    out = []
    if app_port and 0 < int(app_port) < 65536:
        out += [f"127.0.0.1:{int(app_port)}", f"localhost:{int(app_port)}"]
    try:
        services = (yaml.safe_load(compose_text) or {}).get("services") or {}
    except (yaml.YAMLError, AttributeError):
        services = {}
    for name, svc in services.items() if isinstance(services, dict) else ():
        rt = (svc or {}).get("x-runtipi") if isinstance(svc, dict) else None
        port = str((rt or {}).get("internal_port") or "") if isinstance(rt, dict) else ""
        if (rt or {}).get("is_main") and port.isdigit() and re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", str(name)):
            out.append(f"{name}:{port}")
    return out


TRUST_KEYS = ("WIZARD_TRUSTED_HOSTS", "WIZARD_TRUSTED_ORIGINS")


def keep_trusted_hosts(c: Config, app_id: str) -> dict[str, str]:
    """An update regenerates the app's env (app-data/<store>/<id>/app.env) from its settings and the user-config
    app.env; trusted hosts that live only in the generated file are lost, and the app then answers every Wizard
    request with 403 "Unknown host" (#708). Before the update, write the hosts the app trusts now, plus the ones
    trusted_origin_env() derives today, into the user-config app.env, which the update keeps. Only adds hosts,
    never drops one (a list already in user-config wins over the generated one); nothing changes for an app whose
    recipe takes no trusted hosts. Returns what it wrote."""
    text = ""
    for comp in (c.runtipi_root / "repos" / STORE / "apps" / app_id / "docker-compose.yml",
                 c.runtipi_root / "apps" / STORE / app_id / "docker-compose.yml"):
        try:
            text = comp.read_text()
            break
        except OSError:
            continue
    if "WIZARD_TRUSTED_HOSTS" not in text:
        return {}
    from .runtipi import read_env

    def env_of(p: Path) -> dict[str, str]:
        try:
            return read_env(p)
        except OSError:
            return {}
    user_p = c.runtipi_root / "user-config" / STORE / app_id / "app.env"
    user, live = env_of(user_p), env_of(c.runtipi_root / "app-data" / STORE / app_id / "app.env")
    port = live.get("APP_PORT") or ""
    derived = trusted_origin_env(c, app_id, int(port) if port.isdigit() else None) if getattr(c, "home", None) else {}
    mine = own_addresses(text, int(port) if port.isdigit() else None)
    last = set(mine) | {f"http://{h}" for h in mine if h.startswith(("127.0.0.1:", "localhost:"))}
    out = {}
    for k in TRUST_KEYS:
        merged: list[str] = []
        # A value already in user-config is the owner's (or an earlier install's) list: it wins over the generated
        # one, so a host the owner removed there is never revived from app-data (Codex P1).
        for src in (derived.get(k, ""), user[k] if k in user else live.get(k, "")):
            for v in src.split(","):
                v = v.strip()
                if v and v not in merged and re.fullmatch(r"[A-Za-z0-9.:/\[\]-]+", v):
                    merged.append(v)
        # The app's own addresses go last, so the first host stays the Wizard address the browser names
        # (boundary_apps._box_host) when only they could be derived today.
        merged = [v for v in merged if v not in last] + [v for v in merged if v in last]
        if merged and ",".join(merged) != user.get(k, ""):
            out[k] = ",".join(merged)
    if out:
        write_user_env(c.runtipi_root, app_id, out)
    return out


def backfill_owner_login(c: Config, app_id: str) -> bool:
    """A recipe that started declaring WIZARD_OWNER_LOGINS after the app was installed (Files, Tinfoil) gets the
    box owner's tailnet login on update; install is the only other place it is written, so existing boxes would
    otherwise keep admitting any tailnet login. Writes only a missing or empty value, never replaces one."""
    text = ""
    for comp in (c.runtipi_root / "repos" / STORE / "apps" / app_id / "docker-compose.yml",
                 c.runtipi_root / "apps" / STORE / app_id / "docker-compose.yml"):
        try:
            text = comp.read_text()
            break
        except OSError:
            continue
    if "WIZARD_OWNER_LOGINS" not in text:
        return False
    env = c.runtipi_root / "user-config" / STORE / app_id / "app.env"
    from .runtipi import read_env
    try:
        have = read_env(env)        # the same parser Runtipi's env uses: WIZARD_OWNER_LOGINS="" counts as empty
    except OSError:
        have = {}
    if have.get("WIZARD_OWNER_LOGINS"):
        return False
    from . import store_install
    owner = store_install.owner_login()
    if not owner:
        return False
    write_user_env(c.runtipi_root, app_id, {"WIZARD_OWNER_LOGINS": owner})
    return True


def write_user_env(runtipi_root: Path, app_id: str, values: dict[str, str]) -> Path:
    """Merge KEY=VALUE pairs into the app's Runtipi user-config app.env (kept across updates), owner-only."""
    from .gateway_keys import user_config_dir
    p = user_config_dir(runtipi_root, app_id, STORE) / "app.env"
    keep = [l for l in (p.read_text().splitlines() if p.is_file() else [])
            if l.partition("=")[0].strip() not in values]
    p.write_text("\n".join(keep + [f"{k}={v}" for k, v in values.items()]) + "\n")
    p.chmod(0o600)
    return p


def port_free(port: int) -> bool:
    """Nothing listens on this TCP port on any local address (loopback, tailnet, all)."""
    import socket
    for fam, addr in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET, "127.0.0.1")):
        with socket.socket(fam, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((addr, port))
            except OSError:
                return False
    try:
        rows = [l.split() for f in ("/proc/net/tcp", "/proc/net/tcp6") for l in open(f).read().splitlines()[1:]]
    except OSError:
        rows = []
    return not any(len(r) > 3 and r[3] == "0A" and int(r[1].rsplit(":", 1)[1], 16) == port for r in rows)


def free_port(start: int, stop: int = 65000, *, avoid: set[int] | None = None) -> int:
    for p in range(max(1024, start), stop):
        if p not in (avoid or set()) and port_free(p):
            return p
    raise SystemExit("no free port for this app")


def install_failure_reason(urn: str) -> str:
    """Best effort: the App Manager's last logged error line for this app."""
    try:
        p = subprocess.run(["docker", "logs", "--since", "30m", "runtipi"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    name = urn.split(":")[0]
    hits = [l.strip() for l in (p.stdout + p.stderr).splitlines()
            if name in l and any(w in l.lower() for w in ("error", "denied", "failed", "not found", "manifest"))]
    return hits[-1][-300:] if hits else ""


def carry_bundle_state(runtipi_root: Path, app_id: str, store: str = STORE, uid: int | None = None,
                       gid: int | None = None) -> Path | None:
    """Splitting the pre-split wizard-shell bundle (stopped first, see shell_split): the new Agent Service starts
    with the bundle's state (thread dispositions, files, run queue) instead of an empty folder. Copied, never moved,
    and only into an empty folder, so the bundle can still be started again (rollback) and a re-run changes nothing.
    The copy is built beside the target and renamed into place only when complete, owned by the user the Agent
    Service container runs as (`uid`/`gid`); on any error nothing is left behind."""
    src = runtipi_root / "app-data" / store / alongside.LEGACY_BUNDLE / "data"
    dst = runtipi_root / "app-data" / store / app_id / "data"
    if app_id == alongside.LEGACY_BUNDLE or src.is_symlink() or not src.is_dir() or not any(src.iterdir()):
        return None
    if dst.is_dir() and any(dst.iterdir()):
        return None
    for stale in dst.parent.glob(".data.carry-*") if dst.parent.is_dir() else []:   # a copy killed midway
        shutil.rmtree(stale, ignore_errors=True)
    tmp = dst.parent / f".data.carry-{os.getpid()}"
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, tmp, symlinks=True)
        if uid is not None and gid is not None:
            if os.geteuid() == 0:
                for p in [tmp, *tmp.rglob("*")]:
                    os.lchown(p, uid, gid)
            elif os.getuid() != uid:
                raise PermissionError(f"the Agent Service runs as uid {uid}, this command as uid {os.getuid()}")
        if dst.is_dir():
            dst.rmdir()   # empty (checked above)
        tmp.rename(dst)
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise SystemExit(f"could not copy the Wizard shell's state to {app_id} ({e}); nothing was changed. "
                         f"Run it as root (sudo), or as the owner of {src}") from None
    return src


LIFECYCLE_WANT = {"start": {"running"}, "restart": {"running"}, "stop": {"stopped"}}


def app_lifecycle(c: "Config", verb: str, app_id: str, timeout: int = 300) -> dict:
    """start/stop/restart one app through the authenticated App Manager API (the path the web UI uses).
    runtipi-cli talks to the queue directly on [::1]:5672, which the stock compose never publishes (#53).
    A restart of the Agent Service waits for its running chats first (#642)."""
    urn = app_id if ":" in app_id else f"{app_id}:{STORE}"
    if verb == "restart":
        from . import graceful_restart
        if graceful_restart.applies(urn, getattr(c, "home", None), STORE):
            return graceful_restart.restart(c, urn, lambda: _app_lifecycle(c, verb, app_id, urn, timeout),
                                            reason="restart")
    return _app_lifecycle(c, verb, app_id, urn, timeout)


def _app_lifecycle(c: "Config", verb: str, app_id: str, urn: str, timeout: int = 300) -> dict:
    from . import gateway_keys
    rt = c.runtipi()
    if not ((rt.app(urn) or {}).get("app") or {}):
        raise SystemExit(f"{app_id} is not installed")
    getattr(rt, verb)(urn)
    time.sleep(2)
    status = rt.wait_status(urn, LIFECYCLE_WANT[verb] | {"start_error", "stop_error", "restart_error", "missing"}, timeout)
    if verb == "stop" or status == "running":   # an owner's Stop, or it runs again: no longer left stopped (#730)
        from . import update_strand
        update_strand.clear(getattr(c, "home", None), urn)
    out = {"id": app_id, "urn": urn, "action": verb, "status": status}
    if verb != "stop" and urn.partition(":")[0] in gateway_keys.AGENT_SERVICE_APPS:
        try:   # stock Runtipi just opened its key file to everyone, and the gateway ignores it like that (#1832)
            gateway_keys.keep_private(c.home, c.runtipi_root)
        except Exception as e:  # noqa: BLE001 - `wam serve` keeps trying
            print(f"note: the Agent Service's key file is not private yet ({str(e)[:160]})", file=sys.stderr)
    if verb != "stop" and urn.partition(":")[2] == STORE:
        from . import private_folders
        try:   # and an app's sign-in folder (claude-connection#48)
            private_folders.close(c.runtipi_root, urn.partition(":")[0])
        except Exception as e:  # noqa: BLE001 - `wam serve` keeps trying
            print(f"note: {app_id}'s sign-in folder is not private yet ({str(e)[:160]})", file=sys.stderr)
    if status not in LIFECYCLE_WANT[verb]:
        out["error"] = f"{verb} did not finish (status {status}); see `docker logs runtipi`"
    return out


def _app(c: Config, verb: str, app_id: str) -> None:
    """Start/stop one app through the App Manager API (not runtipi-cli; see app_lifecycle)."""
    res = app_lifecycle(c, verb, app_id)
    if res.get("error"):
        raise SystemExit(f"wam app {verb} {app_id} failed: {res['error']}")


def _bundle_queue(port: int) -> dict | None:
    """The bundle's run queue from its health, or None when that can't be read (no answer, or no queue field)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/wizard/health", timeout=5) as r:  # noqa: S310 - loopback
            q = (json.loads(r.read()) or {}).get("queue")
            return q if isinstance(q, dict) else None
    except Exception:  # noqa: BLE001
        return None


def can_carry(runtipi_root: Path, uid: int, gid: int, store: str = STORE) -> str:
    """Why the bundle's state could not be copied for the Agent Service ('' when it can): checked before anything
    is stopped."""
    src = runtipi_root / "app-data" / store / alongside.LEGACY_BUNDLE / "data"
    if not src.is_dir() or src.is_symlink():
        return ""
    if os.geteuid() != 0 and os.getuid() != uid:
        return f"the Agent Service runs as uid {uid}, this command as uid {os.getuid()}: run it with sudo"
    for p in [src, *src.rglob("*")]:
        if p.is_symlink():
            continue
        if not os.access(p, os.R_OK | (os.X_OK if p.is_dir() else 0)):
            return f"{p} is not readable by this user: run it with sudo"
    return ""


def _restore_bundle(c: Config, rt: Runtipi, al: dict | None, remove: list[str] = (), stop: list[str] = ()) -> dict:
    """Best effort, every step tried: uninstall the apps a failed split installed (`remove`; stopped instead if the
    uninstall fails), stop the others (`stop`), point alongside back at the bundle and start it. The bundle is started
    only when no Agent Service can still be running (one writer); otherwise that is reported and it stays stopped."""
    errors, done, still_up = [], [], []
    for app in remove:
        try:
            rt.uninstall(f"{app}:{STORE}")
            if rt.wait_status(f"{app}:{STORE}", {"missing"}, 120) != "missing":
                raise RuntimeError("still installed after 120 s")
            done.append(f"uninstalled {app}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"uninstall {app}: {str(e)[:160]}")
            stop = [*stop, app]
    for app in stop:
        try:
            _app(c, "stop", app)
            if rt.wait_status(f"{app}:{STORE}", {"stopped", "missing"}, 120) not in ("stopped", "missing"):
                raise RuntimeError("did not stop")
            done.append(f"stopped {app}")
        except BaseException as e:  # noqa: BLE001 - SystemExit from runtipi-cli too
            errors.append(f"stop {app}: {str(e)[:160]}")
            if app == "wizard-agent-service":
                still_up.append(app)
    if al:
        try:
            alongside.write_shell_override(c.runtipi_root, STORE, alongside.LEGACY_BUNDLE, c.home, "bundle")
            alongside.set_service_active(c.home, False)
        except Exception as e:  # noqa: BLE001
            errors.append(f"alongside override: {str(e)[:160]}")
    status = "stopped (not started: an Agent Service may still be running)" if still_up else "unknown"
    if not still_up:
        try:
            _app(c, "start", alongside.LEGACY_BUNDLE)
            status = rt.wait_status(f"{alongside.LEGACY_BUNDLE}:{STORE}", {"running"}, 180)
        except BaseException as e:  # noqa: BLE001
            errors.append(f"start {alongside.LEGACY_BUNDLE}: {str(e)[:160]}")
    return {"bundle": status, "done": done, "errors": errors}


def _stopped(rt: Runtipi, app: str) -> bool:
    return rt.wait_status(f"{app}:{STORE}", {"stopped"}, 1) == "stopped"


def shell_split(c: Config, rollback: bool = False, force: bool = False) -> dict:
    """The one ordered upgrade from the wizard-shell bundle to the split pair, and its rollback.
    Split: check the state copy can succeed and refuse while the bundle has live runs (nothing changed yet) -> stop
    the bundle and confirm it stopped -> copy its state -> install the Agent Service, then the shell. Any failure
    after the stop uninstalls what this run installed (or stops it) and starts the bundle again, so a re-run starts
    clean. A run killed after the service install (bundle stopped, service there, no shell) is finished by the next
    run. Splitting again after a rollback (service installed, bundle running) stops the service, sets its earlier
    state aside, copies the bundle's current state and starts it again. Exactly one Agent Service (and so one
    follow-through writer) runs at any time. Rollback: stop both, start the bundle on its own state again (anything
    made after the split stays in the Agent Service's folder). The agent's `wizard` MCP entry is never edited: it
    names the shell's loopback port, which serves the gateway throughout."""
    rt = c.runtipi()
    have = installed_ids(rt)
    bundle, svc, ux = alongside.LEGACY_BUNDLE, "wizard-agent-service", "wizard-ux"
    al = alongside.load(c.home)
    port = int(al["shell"]["port"]) if al else alongside.DEFAULT_SHELL_PORT
    if bundle not in have:
        raise SystemExit(f"no {bundle} bundle on this box: nothing to split or go back to")
    if rollback:
        r = _restore_bundle(c, rt, al, stop=[a for a in (ux, svc) if a in have])
        if r["errors"]:
            raise SystemExit("rollback incomplete: " + "; ".join(r["errors"]) + f" (done: {', '.join(r['done']) or 'nothing'}"
                             f"; bundle {r['bundle']})")
        return {"rolled_back": True, "stopped": r["done"], "bundle": r["bundle"],
                "note": "threads, files and runs made after the split stay in the Agent Service's folder"}
    if ux in have:
        raise SystemExit(f"{ux} is already installed next to the bundle; `wam shell-split --rollback` stops it, "
                         f"`wam uninstall {ux}` removes it")
    bundle_stopped = _stopped(rt, bundle)
    # Killed after the service install: the service still runs and the bundle is stopped. Anything else with the
    # service installed (it was stopped by a rollback) is a split again: the bundle's current state is copied.
    resume = svc in have and bundle_stopped and not _stopped(rt, svc)
    again = svc in have and not resume
    owner = (int(al["agent"]["uid"]), int(al["agent"]["gid"])) if al else (1000, 1000)
    if not resume and (why := can_carry(c.runtipi_root, *owner)):
        raise SystemExit(f"can't copy the Wizard shell's state: {why}. Nothing was changed")
    if not bundle_stopped:
        q = _bundle_queue(port)
        if not force and q is None:
            raise SystemExit(f"the bundle's health ({port}) does not report its run queue, so live runs can't be "
                             "checked; pass --force once you know nothing is running. Nothing was changed")
        if not force and (q.get("active") or q.get("queued")):
            raise SystemExit(f"the bundle has {q.get('active', 0)} running and {q.get('queued', 0)} queued runs; "
                             "split when they finish (or --force). Nothing was changed")
        if again and not _stopped(rt, svc):
            raise SystemExit(f"{svc} is running next to the bundle; `wam shell-split --rollback` first. Nothing was changed")
        _app(c, "stop", bundle)
        if (st := rt.wait_status(f"{bundle}:{STORE}", {"stopped"}, 180)) != "stopped":
            r = _restore_bundle(c, rt, al)
            raise SystemExit(f"the bundle did not stop (status {st}); it was started again ({r['bundle']}), "
                             "nothing else changed")
    carried, installed_now = None, []
    step = "copying the bundle's state"
    try:
        if not resume:
            old = c.runtipi_root / "app-data" / STORE / svc / "data"
            if old.is_dir() and any(old.iterdir()):   # an earlier split's state: keep it aside, start from the bundle's
                old.rename(old.with_name(f"data.before-split-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}"))
            carried = carry_bundle_state(c.runtipi_root, svc, uid=owner[0], gid=owner[1])
        if again:
            step = f"starting {svc} again"
            if al:
                alongside.write_shell_override(c.runtipi_root, STORE, svc, c.home, "service")
                alongside.set_service_active(c.home, True)
            _app(c, "start", svc)
            r1 = {"status": rt.wait_status(f"{svc}:{STORE}", {"running"}, 180)}
        elif resume:
            r1 = {"status": "already installed (resumed)"}
        else:
            step = f"installing {svc}"
            r1 = install(c, svc, _split=True)
            installed_now.append(svc)
        step = f"installing {ux}"
        r2 = install(c, ux, _split=True)
    except (SystemExit, RuntimeError, RuntipiError, OSError) as e:
        now = installed_ids_safe(rt)
        remove = [a for a in (ux, *installed_now) if a in now]
        r = _restore_bundle(c, rt, al, remove=remove, stop=[svc] if svc in now and svc not in installed_now else [])
        tail = ("" if not r["errors"] else " Recovery had problems: " + "; ".join(r["errors"])
                + ". Run `wam shell-split --rollback` once they are fixed.")
        raise SystemExit(f"the split stopped while {step} ({str(e)[:300]}). Recovery: {', '.join(r['done']) or 'nothing to undo'}"
                         f"; bundle {r['bundle']}.{tail} Fix the cause and re-run `wam shell-split`") from None
    return {"split": True, "resumed": resume, "again": again, "carried_from": str(carried) if carried else None,
            "service": r1.get("status"), "shell": r2.get("status"),
            # the agent's `wizard` MCP entry keeps its URL: the shell's loopback port passes the gateway through
            "rollback": "wam shell-split --rollback  (the bundle and its state are kept)"}


def installed_ids_safe(rt: Runtipi) -> set[str]:
    try:
        return installed_ids(rt)
    except Exception:  # noqa: BLE001
        return set()


def alongside_side(rt: Runtipi, apps: dict[str, str], saved: bool) -> bool:
    """True when the Agent Service is the side this box runs: the service if it is running, the bundle if it is
    running, else the saved choice (a reboot or an update can catch both stopped for a moment)."""
    def up(role: str) -> bool:
        return any(rt.wait_status(f"{a}:{STORE}", {"running"}, 1) == "running" for a, r in apps.items() if r == role)
    if not any(r == "service" for r in apps.values()):
        return False
    if up("service"):
        return True
    if up("bundle"):
        return False
    # Neither runs (a reboot, an update): the saved choice; a box split in fresh mode has none, but its shell is
    # installed, which is only allowed after the split.
    return saved or any(r == "shell" for r in apps.values())


def alongside_role(rec: dict, app_id: str) -> str | None:
    """'service', 'shell' or 'bundle' (the pre-split wizard-shell) for the apps alongside mode reconfigures."""
    provides = list(rec.get("provides") or [])
    defaults = slots.load_defaults()
    for slot in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT):   # a default fills its spot before its record says so
        if app_id == (defaults.get(slot) or {}).get("app") and slot not in provides:
            provides.append(slot)
    return alongside.role_of(app_id, provides)


def is_shell(rec: dict, app_id: str) -> bool:
    return alongside_role(rec, app_id) is not None


def _alongside_apps(c: Config, rt: Runtipi | None = None) -> dict[str, str]:
    """app id -> role, for the shell/service apps alongside mode reconfigures: the installed ones when the App
    Manager answers, else the slot defaults."""
    defaults = slots.load_defaults()
    want = {d.get("app") for s, d in defaults.items() if s in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT)}
    want.add(alongside.LEGACY_BUNDLE)
    out = {}
    reg = registry_apps(c)
    have = installed_ids(rt) if rt is not None else (set(reg) if reg else None)
    for app_id in sorted(a for a in want if a):
        if have is not None and app_id not in have:
            continue
        role = alongside_role(reg.get(app_id) or {}, app_id)
        if role:
            out[app_id] = role
    return out


def registry_apps(c: Config) -> dict[str, dict]:
    try:
        return {a["id"]: a for a in json.loads((c.home / "apps.json").read_text()).get("apps") or []}
    except (OSError, ValueError, KeyError):
        return {}


def _app_image(c: Config, st: dict, app_id: str) -> str:
    """The image an installed app runs: its alongside pin, else the first image in its installed compose."""
    if alongside.pin(st, app_id):
        return alongside.pin(st, app_id)
    comp = c.runtipi_root / "apps" / STORE / app_id / "docker-compose.yml"
    try:
        imgs = private.images(yaml.safe_load(comp.read_text()) or {})
    except (OSError, ValueError, yaml.YAMLError):
        return ""
    return imgs[0] if imgs else ""


def _app_fallback_images(c: Config, st: dict, app_id: str) -> list[str]:
    """Images of an app other than its pin that may already be on the box: the one its installed compose runs (the
    alongside override names the pin, the recipe the image before alongside mode), then the previous pin."""
    out = []
    comp = c.runtipi_root / "apps" / STORE / app_id / "docker-compose.yml"
    try:
        out += private.images(yaml.safe_load(comp.read_text()) or {})
    except (OSError, ValueError, yaml.YAMLError):
        pass
    out.append(str((st.get("previous_images") or {}).get(app_id) or ""))
    return [i for i in out if i]


def agent_app_runs(c: Config) -> bool:
    """The Hermes Agent app runs: this box has its own agent. Docker is asked, as the App Manager may be down."""
    try:
        return any(s in ("running", "restarting") for s in _app_container_states(f"hermes-agent:{STORE}"))
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def alongside_refusal(c: Config, home: Path, chosen: bool) -> str | None:
    """#1921: why `wam alongside` must not take a standard box back to a Hermes on this computer. `chosen`: the owner
    asked for that very change (the installer's WIZARD_MODE=alongside, or Include it in Health)."""
    if alongside.load(c.home) or not agent_app_runs(c):
        return None
    if chosen and alongside.api_up(alongside.api_origin(home)):
        return None
    return ("nothing was changed: this Wizard has its own agent, the Hermes Agent app, which is running. If an app can't "
            "reach the agent, run `wam app update <app>`. To go back to the Hermes on this computer, run `wam app stop "
            "hermes-agent` first, then `wam alongside`")


def alongside_cmd(c: Config, detect_only: bool, off: bool, hermes_home: str | None, shell_port: int | None,
                  share_history: bool | None = None, share_sessions: bool | None = None, chosen: bool = False) -> dict:
    home = alongside.hermes_home(hermes_home)
    if detect_only:
        return alongside.detect(home)
    if off:
        from . import alongside_off, host_dashboard
        roles = _alongside_apps(c)
        alongside_off.begin(c.home, c.runtipi_root, STORE, roles)   # who owns the apps' data, while it is known
        was = alongside.disable(c.home)
        host_leftovers.schedules(c)        # a box that had switched before: its own agent runs them again
        alongside_off.receipt_fresh(c.home)
        host_dashboard.disable()
        apps = sorted(roles)
        removed = [a for a in apps if alongside.remove_shell_override(c.runtipi_root, STORE, a)]
        from . import private_first as _pf   # WAM#759: the fresh-mode override keeps the recorded private-first block
        for a in removed:
            if roles.get(a) in _pf.ROLES:
                _pf.sync_app(c.home, c.runtipi_root, STORE, a)
        removed += [a for a in claude_login_off(c) if a not in removed]
        session_mounts.ensure_timer(c.home, c.runtipi_root, False)
        cleared = host_dashboard.clear(c.home, c.runtipi_root, STORE)     # before the restarts below
        done = finish_alongside_off(c) or {}
        dash = None
        try:
            rt = c.runtipi()
            if was and "hermes-agent" in installed_ids(rt):     # stopped to run alongside: it is the agent again
                start_stopped_apps(c, rt, ["hermes-agent"])
            dash = standard_dashboard(c, rt)
        except (RuntipiError, OSError, AttributeError) as e:
            print(f"note: apps not connected to the Hermes Agent app yet ({str(e)[:120]}); `wam bootstrap` does it",
                  file=sys.stderr)
        if cleared or dash:
            done["agent_dashboard"] = {**(dash or {}), "cleared": cleared}
        left = [a for a in removed if a not in done.get("restarted", [])]
        steps = [f"wam app update {a}" for a in left]
        if was:   # the container main agent, and the API key the Agent Service shares with it
            steps.append("wam bootstrap")
        return {"mode": "fresh", "was_alongside": was, "shell_override_removed": bool(removed), "overrides_removed": removed,
                **{k: v for k, v in done.items() if v}, "next": " && ".join(steps) or "nothing to update"}
    why = alongside_refusal(c, home, chosen or os.environ.get("WIZARD_MODE") == "alongside")
    if why:
        raise SystemExit(why)
    host_leftovers.back_for_alongside(c)
    st = alongside.enable(c.home, home, shell_port, share_history, share_sessions)
    out = {k: v for k, v in st.items() if k != "detected"}
    out["detected"] = st["detected"]
    out["session_mounts_timer"] = session_mounts_timer(c, st)
    try:
        rt = c.runtipi()
        apps = _alongside_apps(c, rt)
        # Only the side that runs: after the split the bundle stays stopped (rollback material), and before it the
        # split apps aren't started. Naming the other side in `next` would start a second Agent Service.
        # Which side runs is decided by run status, not install status: after a rollback the Agent Service is
        # installed but stopped. (A box split before alongside mode was turned on has no saved flag yet.)
        active = alongside_side(rt, apps, bool((st.get("service") or {}).get("active")))
        if active != bool((st.get("service") or {}).get("active")):
            alongside.set_service_active(c.home, active)
        apps = {a: r for a, r in apps.items() if (r != "bundle") == active} or apps
        for app_id, role in apps.items():
            alongside.write_shell_override(c.runtipi_root, STORE, app_id, c.home, role)
            if role != "shell":   # it now runs as the owner: hand it the state the recipe's uid wrote
                # Folder hand-overs are upkeep every earlier run already did: one that fails (a download, Docker)
                # is reported and retried on the next run, never a reason to stop the whole update (wizard-os#1251).
                image, spare = _app_image(c, st, app_id), _app_fallback_images(c, st, app_id)
                for key, step in (("state_adopted", lambda: alongside.adopt_state(
                                       c.runtipi_root, STORE, app_id, image, fallbacks=spare)),
                                  ("media_adopted", lambda: alongside.adopt_media(
                                       c.runtipi_root, image, alongside.container_user(st["agent"]), fallbacks=spare))):
                    try:
                        if step():
                            out.setdefault(key, []).append(app_id)
                    except (SystemExit, subprocess.SubprocessError, OSError) as e:
                        why = e.code if isinstance(e, SystemExit) else e
                        out.setdefault("warnings", []).append(f"{app_id}: {str(why)[:400]}")
        order = sorted(apps, key=lambda a: apps[a] != "service") if apps else []   # the service first
        dash = host_dashboard_cmd(c, rt)
        if dash.get("state") != "skipped":
            out["host_dashboard"] = {k: v for k, v in dash.items() if k != "changed_apps"}
        reg_apps = registry_apps(c)
        login = claude_login_cmd(c, {a: (reg_apps.get(a) or {}).get("provides") or [] for a in installed_ids(rt)})
        if login.get("apps"):
            out["claude_login"] = login
        # Connection apps (ChatGPT, Claude) whose dashboard address/login this run changed, or whose running
        # containers still carry an old one (a tailnet move): recreate them now. Runtipi reads app.env only when it
        # creates a container, so without this they keep the old address until someone restarts them by hand.
        # Only when the dashboard is up: recreating against a dashboard that failed to (re)start would trade a
        # still-usable app for one pointing at nothing. The error is reported and the next run retries.
        dash_changed = dash.get("changed_apps") or [] if dash.get("state") == "ready" else []
        changed = [a for a in [*dash_changed, *(login.get("changed_apps") or [])] if a not in apps]
        if changed:
            out["recreated"] = recreate_apps(c, rt, list(dict.fromkeys(changed)))
            order += [a for a, r in out["recreated"].items() if r.startswith("error") and a not in order]
        if order:
            out["next"] = " && ".join(f"wam app update {a}" for a in order) + "  (applies the alongside settings)"
        write_registry(c, rt)
    except (RuntipiError, OSError) as e:
        out["note"] = f"App Manager not reachable yet ({str(e)[:120]}); settings are saved and apply on install"
    room = alongside_backup_room(c)
    if room:
        out["backup"] = room
        if not room["fits"]:
            print("note: " + room["note"], file=sys.stderr)
    return out


def finish_alongside_off(c: Config, rt: Runtipi | None = None, only: set[str] | None = None) -> dict | None:
    """Complete a switch out of alongside mode (wam/alongside_off.py, #1839): the apps that ran as the owner get their
    data handed to the user their recipe runs as, and restart without the alongside settings. None: nothing to do."""
    from . import alongside_off
    if not getattr(c, "home", None) or not getattr(c, "runtipi_root", None) or alongside.load(c.home):
        return None
    rec = alongside_off.load(c.home) or alongside_off.stranded(c.home, c.runtipi_root, STORE, _alongside_apps(c))
    if not rec or not rec["apps"]:
        return None
    try:
        rt = rt or c.runtipi()
        have = installed_ids(rt)
    except (RuntipiError, OSError, AttributeError) as e:
        return {"errors": {"app-manager": f"not reachable yet ({str(e)[:120]}); the next `wam bootstrap` goes on"}}
    rec["apps"] = {a: p for a, p in rec["apps"].items() if a in have}

    def is_up(app_id: str) -> bool:
        # The network watch of `wam serve` may be restarting it right now, because its override just changed.
        urn = f"{app_id}:{STORE}"
        return rt.wait_status(urn, {"running", "stopped"}, 180) != "stopped" or \
            any(s in ("running", "restarting") for s in _app_container_states(urn))

    def run(verb: str, app_id: str) -> None:
        res = app_lifecycle(c, verb, app_id)
        if res.get("error"):
            raise RuntimeError(res["error"])

    out = alongside_off.finish(c.home, rec, runtipi_root=c.runtipi_root, store=STORE, only=only, is_up=is_up,
                               stop=lambda a: run("stop", a), start=lambda a: run("start", a),
                               images=lambda a: _app_fallback_images(c, {}, a))
    for app_id, why in out["errors"].items():
        print(f"WARNING: {app_id} is not switched to standard mode yet: {why}", file=sys.stderr)
    return out


def standard_dashboard(c: Config, rt: Runtipi, only: str | None = None) -> dict | None:
    """#1921: on a box that ran alongside a host Hermes and doesn't any more, the apps that sign in through the agent's
    dashboard go to the Hermes Agent app: its address, its login, and a restart of each whose containers still carry
    the old ones. Safe to repeat. None: nothing to do. `only`: just this app, which the caller restarts.
    {"restarted": [...], "errors": {id: why}}"""
    from . import host_dashboard as hd
    if not getattr(c, "home", None) or alongside.load(c.home) or not hd.env_path(c.home).is_file():
        return None
    hd.disable()
    hd.clear(c.home, c.runtipi_root, STORE, only)
    have = installed_ids(rt)
    agent = hd.settings(c.runtipi_root, STORE, hd.AGENT_APP) if hd.AGENT_APP in have else {}
    password = agent.get(hd.PASSWORD_VAR)
    if not password:
        return None
    login = {hd.PASSWORD_VAR: password, hd.USERNAME_VAR: agent.get(hd.USERNAME_VAR) or hd.USER}
    out: dict = {"restarted": [], "errors": {}}
    for app_id, url_vars in hd.consumers(c.runtipi_root, STORE, have - {hd.AGENT_APP}).items():
        env = hd.settings(c.runtipi_root, STORE, app_id)
        if only not in (None, app_id) or any(env.get(v) and env[v].rstrip("/") != hd.STANDARD_URL for v in url_vars):
            continue      # the owner sends it to another dashboard
        if hd.own_login(c.runtipi_root, STORE, app_id) not in (None, password):
            continue      # the owner gave it a login himself
        urn = f"{app_id}:{STORE}"
        try:
            app = (rt.app(urn) or {}).get("app") or {}
            if env.get(hd.PASSWORD_VAR) != password:
                rt.req("PATCH", f"/app-lifecycle/{urn}/update-config", {**(app.get("config") or {}), **login}, timeout=120)
            if not only and app.get("status") == "running" \
                    and hd.carries_other(c.runtipi_root, STORE, app_id, url_vars, password):
                res = app_lifecycle(c, "restart", urn)
                if res.get("error"):
                    raise RuntimeError(res["error"])
                out["restarted"].append(app_id)
        except (SystemExit, RuntimeError, OSError) as e:
            out["errors"][app_id] = f"not connected to the Hermes Agent app yet: {e}"[:200]
    return out if out["restarted"] or out["errors"] else None


def connect_dashboard(c: Config, rt: Runtipi, app_id: str) -> None:
    """Point one app, about to be restarted, at the dashboard of the agent this box runs (#1921)."""
    if app_id == "hermes-agent" or not getattr(c, "home", None) or app_id not in host_dashboard_consumers(c, {app_id}):
        return
    out = host_dashboard_cmd(c, rt, only={app_id}) if alongside.load(c.home) else \
        standard_dashboard(c, rt, only=app_id) or {}
    why = out.get("error") or (out.get("errors") or {}).get(app_id) or (out.get("state") == "refused" and out["note"])
    if why:
        print(f"note: {app_id} may not reach the agent: {why}", file=sys.stderr)


def share_agent_key(c: Config, rt: Runtipi) -> bool:
    """After alongside mode the Agent Service still holds the host Hermes' API key; the container agent has its own.
    Save that one and restart the service. True when done (or already the same)."""
    from . import alongside_off
    from .runtipi import read_env
    rec = alongside_off.load(c.home) if getattr(c, "home", None) else None
    if not rec or not rec.get("agent_key"):
        return False
    services = [a for a, r in _alongside_apps(c, rt).items() if r != "shell"]
    env = c.runtipi_root / "app-data" / STORE / "hermes-agent" / "app.env"
    key = read_env(env).get("HERMES_API_KEY") if env.is_file() else None
    if not key or not services or "hermes-agent" not in installed_ids(rt):
        return False
    for app_id in services:
        urn = f"{app_id}:{STORE}"
        app = (rt.app(urn) or {}).get("app") or {}
        current = app.get("config") or {}
        if current.get("WIZARD_HERMES_API_KEY") != key:
            rt.req("PATCH", f"/app-lifecycle/{urn}/update-config", {**current, "WIZARD_HERMES_API_KEY": key}, timeout=120)
        # Also when the saved key already matches: an earlier run may have saved it and failed to restart.
        if app.get("status") == "running":
            res = app_lifecycle(c, "restart", app_id)
            if res.get("error"):
                raise RuntimeError(res["error"])
    alongside_off.save(c.home, {**rec, "agent_key": False})
    return True


def switched_agent_runtime(c: Config, rt: Runtipi) -> dict | None:
    """After alongside mode (#1917): the agent runtime helper, which alongside boxes never get from WizardOS. Without it
    a switched box could make no agents and reach no USB phone until the next update. None: no switch to finish."""
    from . import alongside_off
    from . import agent_runtime as ar
    rec = alongside_off.load(c.home) if getattr(c, "home", None) else None
    if not rec or not rec.get("runtime"):
        return None
    try:
        res = install_agent_runtime(c, rt, switched=True)
        if res["state"] == "ready" and rec["runtime"] == "restart" and "restart" not in res:   # an earlier one failed
            res["restart"] = recreate_apps(c, rt, [res["app"]])[res["app"]]
    except (SystemExit, RuntimeError, RuntipiError, OSError, subprocess.SubprocessError) as e:
        res = {"state": "failed", "reason": str(e)[:300]}
    if res["state"] in ("ready", "kept"):
        alongside_off.save(c.home, {**rec, "runtime": "restart" if runtime_failed(res) else False})
    if res["state"] != "ready" or res.get("set_aside") or runtime_failed(res):
        print(f"note: {ar.describe(res)}", file=sys.stderr)
    return res


def alongside_backup_room(c: Config) -> dict | None:
    """With nightly backups on, the work space the next one needs now that the host Hermes is the main agent, in
    plain words (#960): a host Hermes too big for this disk is left out of the backup, never the whole backup."""
    try:
        from .backup import capture
        from .backup.box import Box, human
        box = Box(c.home, c.runtipi_root)
        if not capture.schedule_on(box):
            return None
        r = capture.stream_room(box)
    except Exception as e:  # noqa: BLE001 - an estimate: never stops alongside mode
        return {"note": f"could not estimate the nightly backup's disk space ({str(e)[:120]})", "fits": True}
    need, free = human(r["need"]), human(r["free"])
    if r["fits"]:
        note = f"the nightly backup includes the main agent: it needs about {need} of free disk, {free} is free"
    elif r["host_left_out"]:
        note = (f"not enough disk to back up the main agent: the nightly backup needs about {need} of free disk "
                f"with it and {free} is free, so it backs up everything else and leaves the main agent out until "
                "you free up disk space")
    else:
        note = (f"not enough disk for the nightly backup: it needs about {need} of free disk and {free} is free; "
                "free up disk space")
    return {"need_bytes": r["need"], "free_bytes": r["free"], "fits": r["fits"],
            "main_agent_left_out": r["host_left_out"], "note": note}


def _shares_session_files(st: dict | None) -> bool:
    shell = (st or {}).get("shell") or {}
    return bool(shell.get("share_sessions")) and not shell.get("share_history")


def session_mounts_timer(c: Config, st: dict) -> str:
    """The every-minute remount timer runs only while --share-sessions file mounts are in use (#577)."""
    return session_mounts.ensure_timer(c.home, c.runtipi_root, _shares_session_files(st))


def _agent_side(c: Config, st: dict, rt: Runtipi | None = None) -> tuple[str, str]:
    """(app id, role) of the side that reads Hermes's state.db: the Agent Service after the split, else the bundle."""
    apps = _alongside_apps(c, rt)
    active = bool((st.get("service") or {}).get("active"))
    want = "service" if active else "bundle"
    app_id = next((x for x, r in apps.items() if r == want),
                  "wizard-agent-service" if active else alongside.LEGACY_BUNDLE)
    return app_id, apps.get(app_id) or want


def refresh_session_mounts(c: Config) -> dict:
    """`wam alongside --refresh-mounts` (the timer): when Hermes replaced state.db-wal/-shm since the Agent Service's
    file mounts were made, and all three files exist again, rewrite its override and restart it so the container
    reads the live files (#577). Otherwise change nothing."""
    st = alongside.load(c.home)
    if not st or not _shares_session_files(st):
        return {"state": "skipped", "reason": "session files are not shared (wam alongside --share-sessions)"}
    app_id, role = _agent_side(c, st)
    ovr = c.runtipi_root / "user-config" / STORE / app_id / "docker-compose.yml"
    text = ovr.read_text() if ovr.is_file() else ""
    if not alongside.session_db_mounted(text, app_id):
        return {"state": "skipped", "app": app_id, "reason": "no session mounts in the override yet"}
    out = {"app": app_id, **session_mounts.plan(text, st["agent"]["hermes_home"])}
    if out["state"] != "stale":
        return out
    alongside.write_shell_override(c.runtipi_root, STORE, app_id, c.home, role)
    try:
        res = recreate_apps(c, c.runtipi(), [app_id])[app_id]
    except (RuntipiError, OSError) as e:
        res = f"error: {str(e)[:160]}"
    out["restart"] = res
    if res.startswith("error"):
        # The container still holds the old files: put the old stamp back so the next run retries.
        ovr.write_text(text)
        out["state"] = "error"
    else:   # recreated, or stopped (its next start mounts the live files)
        out["state"] = "refreshed" if res == "recreated" else "rewritten"
    return out


def browser_boundary_cmd(c: Config, args) -> int:
    """`wam browser-boundary status|on|off` (wizard-os#133). On mints the shell-only token and hands it to the Agent
    Service and the shell; off removes both (the way back). A new box starts with it on (settle_browser_boundary)."""
    from . import browser_boundary as bb
    try:
        rt = c.runtipi()
    except (RuntipiError, OSError):
        rt = None
    ids = sorted(_alongside_apps(c, rt))
    if args.action == "status":
        res = bb.status(c.home, c.runtipi_root, STORE, ids)
    else:
        try:
            res = bb.set_box(c.home, c.runtipi_root, STORE, ids, args.action == "on", dry_run=args.dry_run)
        except ValueError as e:   # nothing was recorded or written
            raise SystemExit(f"browser boundary unchanged: {e}")
        if res["changed"] and not args.no_restart:
            res["restart"] = (recreate_apps(c, rt, res["changed"]) if rt is not None else
                              {a: "error: the App Manager could not reach Runtipi; restart this app" for a in res["changed"]})
        res["next"] = "restart the App Manager (wam serve) so its own routes follow"
        if args.action == "on":   # WAM#1043: the owner's choice stands; say which apps would open blank
            try:
                blank = boundary_app_check(c)["blank"]
            except Exception:  # noqa: BLE001 - a note only
                blank = []
            if blank:
                res["would_open_blank"] = {b["name"]: b["why"] for b in blank}
    print(json.dumps(res, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in res.items()))
    return 1 if any(str(v).startswith("error") for v in (res.get("restart") or {}).values()) else 0


def private_first_cmd(c: Config, args) -> int:
    """`wam private-first status|on|off|clear` (WAM#759, wizard-os#676): put WIZARD_PRIVATE_FIRST=1 (on) or 0 (off) in
    the Agent Service's env, or with clear take it out (the shell tweak wizard/private-first-setup decides again). The
    installer runs it before bootstrap when given WIZARD_PRIVATE_FIRST, so first-run setup sees it on a box with no
    Look file yet. Without it nothing is recorded and nothing changes."""
    from . import private_first as pf
    try:
        rt = c.runtipi()
    except (RuntipiError, OSError):
        rt = None
    ids = sorted(a for a, r in _alongside_apps(c, rt).items() if r in pf.ROLES)
    if args.action == "status":
        res = pf.status(c.home, c.runtipi_root, STORE, ids)
    else:
        value = {"on": "1", "off": "0", "clear": None}[args.action]
        try:
            res = pf.set_box(c.home, c.runtipi_root, STORE, ids, value, dry_run=args.dry_run)
        except ValueError as e:   # nothing was recorded or written
            raise SystemExit(f"private first unchanged: {e}")
        if res["changed"] and not args.no_restart and not args.dry_run:
            res["restart"] = (recreate_apps(c, rt, res["changed"]) if rt is not None else
                              {a: "error: the App Manager could not reach Runtipi; restart this app" for a in res["changed"]})
        if value == "1" and not args.dry_run:
            # WAM#836: Welcome offers Tinfoil first on a private-first box; cache its image now, in the background,
            # so Connect Tinfoil doesn't wait for a ~300 MB download. Never installs it; never fails this command.
            from . import recommended
            if recommended.spawn_private_first(c):
                res["prefetch"] = "started"
    print(json.dumps(res, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in res.items()))
    return 1 if any(str(v).startswith("error") for v in (res.get("restart") or {}).values()) else 0


def install_agent_runtime(c: Config, rt: Runtipi | None, apply: bool = True, restart: bool = True,
                          switched: bool = False) -> dict:
    """Install or update the host agent runtime helper, wire the fresh-mode Agent Service to it through a Unix socket,
    and restart the Agent Service when its settings changed (wizard-agent-service#582)."""
    from . import agent_runtime as ar
    ids = [a for a, r in _alongside_apps(c, rt).items() if r in ar.ROLES]
    res = ar.install(c.home, c.runtipi_root, ids, STORE, alongside_box=bool(alongside.load(c.home)), apply=apply,
                     switched=switched)
    if (res.get("override_changed") or res.get("token_replaced")) and restart:
        res["restart"] = (recreate_apps(c, rt, [res["app"]]).get(res["app"]) if rt is not None
                          else "error: the App Manager could not reach Runtipi; restart this app")
    return res


def runtime_failed(res: dict) -> bool:
    return res.get("state") == "failed" or str(res.get("restart") or "").startswith("error")


def agent_runtime_cmd(c: Config, args) -> int:
    """`wam agent-runtime`."""
    from . import agent_runtime as ar
    try:
        rt = c.runtipi()
    except (RuntipiError, OSError):
        rt = None
    res = install_agent_runtime(c, rt, apply=not args.dry_run, restart=not args.no_restart)
    print(json.dumps(res, indent=2) if args.json else ar.describe(res))
    return 1 if runtime_failed(res) else 0


def stock_move_cmd(c: Config, step: str, base: str | None = None) -> int:
    """`wam stock-move <step>` (wizard-os#822): the installer's steps to move an existing box between the App Manager
    and stock Runtipi (wam/stock_move.py). Prints JSON; a refused move exits 2 with the reason and changes nothing
    (3: ask again after this run's Hermes update)."""
    from . import stock_move as sm, stock_runtipi
    box = sm.Box(c.runtipi_root)
    restart = lambda ids: recreate_apps(c, c.runtipi(), ids)  # noqa: E731
    try:
        if step == "check":
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            p, clone = sm.check(c.runtipi_root, c.home, box, stock_runtipi.store_url(), stamp, base=base)
            shutil.rmtree(clone, ignore_errors=True)
            res = p
        elif step == "preflight":
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            res = sm.preflight(c.runtipi_root, c.home, box, stock_runtipi.store_url(), stamp, base=base)
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 2
        elif step == "to-stock":
            res = sm.to_stock(c.runtipi_root, c.home, box, stock_runtipi.store_url())
        elif step == "finish":
            res = sm.finish(c.runtipi_root, c.home, box, restart=restart, prepare=lambda: _prepare_shares(c))
        elif step == "undo":
            res = sm.undo(c.runtipi_root, c.home, box)
        elif step == "to-fork":
            res = sm.to_fork(c.runtipi_root, c.home, box)
        else:
            res = sm.settle(c.home, restart=restart, start=lambda ids: start_stopped_apps(c, c.runtipi(), ids))
    except sm.MoveRefused as e:
        print(str(e), file=sys.stderr)
        return 3 if isinstance(e, sm.MoveLater) else 2
    print(json.dumps(res, indent=2))
    return 1 if res.get("failed") else 0


def _prepare_shares(c: Config) -> None:
    from .stock_grants import Grants
    try:
        Grants(c.runtipi_root, c.runtipi(), c.home).prepare()
    except Exception as e:  # noqa: BLE001 - `wam serve` writes them on its next look and restarts those apps
        print(f"note: file shares not prepared before the restarts ({str(e)[:160]})", file=sys.stderr)


def recreate_apps(c: Config, rt: Runtipi, ids: list[str]) -> dict[str, str]:
    """Restart (Runtipi regenerates app.env and force-recreates the containers) each RUNNING app; a stopped app
    picks the settings up on its next start. app id -> recreated | not running (...) | error: ..."""
    out = {}
    for app_id in ids:
        urn = f"{app_id}:{STORE}"
        try:
            status = ((rt.app(urn) or {}).get("app") or {}).get("status")
            if status != "running":
                out[app_id] = f"not running ({status or 'not installed'}); applies on its next start"
                continue
            res = app_lifecycle(c, "restart", urn)
            out[app_id] = f"error: {res['error']}" if res.get("error") else "recreated"
        except (Exception, SystemExit) as e:  # noqa: BLE001 - reported per app; never fails the alongside run
            out[app_id] = f"error: {str(e)[:160] or type(e).__name__}"
    return out


def start_stopped_apps(c: Config, rt: Runtipi, ids: list[str]) -> dict[str, str]:
    """Start each app that is not running (the way back from stock Runtipi, wizard-os#822: an app that ran before the
    move runs after it). app id -> running (already was) | started | error: ..."""
    out = {}
    for app_id in ids:
        urn = f"{app_id}:{STORE}"
        try:
            app = (rt.app(urn) or {}).get("app") or {}
            if not app:
                out[app_id] = "error: not installed"
                continue
            if app.get("status") == "running":
                out[app_id] = "running"
                continue
            res = app_lifecycle(c, "start", urn)
            out[app_id] = f"error: {res['error']}" if res.get("error") else "started"
        except (Exception, SystemExit) as e:  # noqa: BLE001 - reported per app
            out[app_id] = f"error: {str(e)[:160] or type(e).__name__}"
    return out


def approve_default_shares(c: Config, rt) -> list[dict]:
    """Fresh mode: the owner's install is the consent for a folder share one default app declares on another (the
    Hermes Agent app mounts the Claude app's `claude-login`, the Claude Code sign-in its subscription provider uses).
    The App Manager never approves a new pair by itself (owner share grants), and nothing asked the owner, so on a fresh
    box the agent ran without the sign-in and every chat said Claude Code had no login. Only default-app pairs, only
    pending proposals, only running consumers: a share the owner denied or revoked stays that way, and a stopped app
    stays stopped."""
    default_ids = {d.get("app") for d in slots.load_defaults().values() if d.get("app")}
    installed = set(installed_ids(rt))
    done = []
    for consumer in sorted(default_ids & installed):
        # Approving recreates the consumer (compose down + up): never start an app the owner stopped.
        if ((rt.app(f"{consumer}:{STORE}") or {}).get("app") or {}).get("status") != "running":
            continue
        for g in rt.req("GET", f"/apps/{consumer}:wizardapps/proposed-grants") or []:
            if not isinstance(g, dict) or g.get("kind") != "share" or g.get("from") != consumer:
                continue
            if g.get("to") not in default_ids or g.get("to") not in installed:
                continue
            rt.req("POST", f"/apps/{consumer}:wizardapps/share-grants", {"to": g["to"], "share": g.get("share"), "approve": True})
            done.append({"from": consumer, "to": g["to"], "share": g.get("share")})
    return done


def link_claude_login(c: Config, app_id: str, provides: list, store_first: bool = False) -> None:
    """Install/update on an alongside box: the app (Claude, or one that mounts the shared Claude login) gets the
    host Hermes' own sign-in before it starts. Never fails the install or update; `wam alongside` repairs it."""
    try:
        for name, r in claude_login_cmd(c, {app_id: provides}, store_first).get("apps", {}).items():
            if r.get("state") == "error":
                print(f"note: {name} keeps its own Claude sign-in ({r.get('error')}); run `wam alongside`",
                      file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"note: Claude login not linked ({str(e)[:120]}); run `wam alongside`", file=sys.stderr)


def claude_login_cmd(c: Config, apps: dict[str, list], store_first: bool = False) -> dict:
    """Alongside: point each installed Claude connection app, and every other app whose recipe mounts the shared
    Claude login (an agent app, #1645), at the host Hermes' own Claude Code login folder (wam/claude_login.py), so
    they all use the one sign-in the app's auto-renew and Connect/Test keep alive. Never copies a token.
    `apps` = app id -> provides. Returns {apps: {id: result}, changed_apps: [...]} (changed apps need an update)."""
    from . import claude_login
    al = alongside.load(c.home)
    if not al:
        return {"state": "skipped", "note": "not an alongside box (fresh boxes share the Claude volume)"}
    a = al.get("agent") or {}
    if not a.get("hermes_home") or a.get("uid") is None or a.get("gid") is None:
        return {"state": "skipped", "note": "alongside state names no host Hermes; run `wam alongside`"}
    hh = Path(a["hermes_home"])
    cfg = alongside._config(hh)
    out: dict = {"apps": {}, "changed_apps": []}
    rootless = None
    for app_id, provides in sorted(apps.items()):
        if not claude_login.is_consumer(app_id, provides) and \
                not claude_login.shares_login(c.runtipi_root, STORE, app_id, store_first):
            continue
        if rootless is None:
            rootless = alongside.docker_rootless()
        try:
            r = claude_login.ensure(c.runtipi_root, STORE, app_id, provides, hh, int(a["uid"]), int(a["gid"]),
                                    rootless, cfg, store_first)
        except (ValueError, OSError) as e:
            r = {"state": "error", "error": str(e)[:200], "changed": False}
        out["apps"][app_id] = {k: v for k, v in r.items() if k != "changed"}
        if r.get("changed"):
            out["changed_apps"].append(app_id)
    return out


def claude_login_off(c: Config) -> list[str]:
    """`wam alongside --off`: Claude apps go back to their own volume (only what claude_login wrote is removed)."""
    from . import claude_login
    base = c.runtipi_root / "user-config" / STORE
    return [d.name for d in sorted(base.iterdir()) if d.is_dir() and claude_login.remove(d / "docker-compose.yml")] \
        if base.is_dir() else []


def host_dashboard_consumers(c: Config, ids: set[str]) -> dict[str, list[str]]:
    from . import host_dashboard
    return host_dashboard.consumers(c.runtipi_root, STORE, ids)


def host_dashboard_cmd(c: Config, rt: Runtipi | None = None, apply: bool = True, only: set[str] | None = None) -> dict:
    """Alongside: run the host Hermes dashboard for apps that sign in through it (e.g. ChatGPT) and point them at it.
    `only`: point just these apps (see host_dashboard.ensure)."""
    from . import host_dashboard
    al = alongside.load(c.home)
    if not al:
        return {"state": "skipped", "note": "not an alongside box (fresh boxes use the Hermes Agent app's dashboard)"}
    if not alongside.api_up(al["agent"]["origin"]) and agent_app_runs(c):     # #1921: never point apps at a dead agent
        return {"state": "refused", "note": "nothing was changed: the Hermes on this computer does not answer, and the "
                "Hermes Agent app runs here. Start that Hermes (`hermes gateway start`), or make the app this Wizard's "
                "agent: `wam alongside --off && wam bootstrap`"}
    rt = rt or c.runtipi()
    try:
        return host_dashboard.ensure(c.home, c.runtipi_root, STORE, installed_ids(rt), alongside.hermes_binary(),
                                     al["agent"]["hermes_home"], write_user_env, apply=apply,
                                     **({"only": set(only)} if only is not None else {}))
    except OSError as e:
        return {"state": "error", "error": str(e)[:200]}


def store_data_cmd(c: Config, apply: bool = True) -> dict:
    """Install/refresh the App Store browse-data service for the installed shell and route it, with the owner-gated
    Store Get listener, on the shell's tailnet ports. Alongside boxes name their ports in alongside.json; fresh boxes
    (Runtipi apps on loopback ports) take them from apps.json."""
    from . import links, store_data
    al = alongside.load(c.home)
    reg = write_registry(c, c.runtipi())
    if al:
        shell_port = int((al.get("shell") or {}).get("port") or 0)
        svc_port = int((al.get("service") or {}).get("port") or 0)
    else:
        shell_port, svc_port = store_data.fresh_ports(reg)
        if not shell_port:
            return {"state": "skipped", "note": "no Wizard shell with a loopback port is installed"}
    out = store_data.ensure(reg, apply=apply, service=f"http://127.0.0.1:{svc_port}" if svc_port else None)
    out["mode"] = "alongside" if al else "fresh"
    if out.get("state") == "ready" and apply and shutil.which("tailscale") and shell_port:
        ts = links.tailnet()
        if ts["state"] != "Running" or not ts["host"]:
            out["tailnet"] = "Tailscale isn't connected yet; rerun after `sudo tailscale up`"
        else:
            out.update(store_data.publish_routes(ts["host"], shell_port))
    return out


def capability_providers(c: Config, name: str) -> list[str] | None:
    """The listed apps whose `provides:` holds `name`, when `name` is a capability and no app id (wizard-mail#38:
    Mail `uses: [mail-calendar]`, which wizard-google and wizard-microsoft provide). None when `name` is an app
    any route of `resolve_any` knows, when nothing provides it, or when the index can't be asked: the caller then
    treats it as an app id, as before."""
    from . import test_catalog
    if "/" in name or name in c.private_apps or release_pins.resolve(name) or test_catalog.resolve(name) \
            or slots.repo_for(name):
        return None
    try:
        if index.search(c.index, id=name):
            return None
        listed = index.all_listed(c.index)
    except index.IndexError_:
        return None
    found = [str(a["id"]) for a in listed if name in (a.get("provides") or []) and a.get("id") and a["id"] != name]
    return list(dict.fromkeys(found)) or None


def resolve_any(c: Config, ref: str, *, pin_repo: str | None = None) -> dict:
    """Explicit pinned catalog first, owner aliases next, then the public index/private repo fallback.

    An alias cannot silently replace an opted-in immutable catalog release. Its manifest identity is checked
    inside prepare before any image load/pull or store mutation.
    `pin_repo`: fetch the release pin's commit from this repo instead (the repo's current name when the release
    still pins its old one, #1047), so the box keeps the name it already follows.
    On a stock-Runtipi box (wizard-os#822) the git store is the only source: see stock_record.
    """
    from . import stock_runtipi
    if stock_runtipi.on(getattr(c, "home", None)):
        return stock_record(c, ref)
    pinned = release_pins.resolve(ref)
    if pinned:
        if pin_repo:
            pinned = {**pinned, 'repo': pin_repo}
        return private.prepare(c.runtipi_root, STORE, pinned['repo'], source_pin=pinned)
    from . import test_catalog
    pinned = test_catalog.resolve(ref)
    if pinned:
        return private.prepare(c.runtipi_root, STORE, pinned['repo'], release=pinned)
    if ref in c.private_apps:
        repo = c.private_apps[ref]
        try:
            return private.prepare(c.runtipi_root, STORE, repo, expected_id=ref)
        except private.PrivateError as pe:
            raise SystemExit(f"{ref}: private_apps alias to {repo} failed: {pe}") from None
    try:
        rec = index.resolve(c.index, ref)
        if rec.get("outage"):
            # WAM#1470: unlisted only because GitHub failed the index's re-check. The App Manager's index store
            # can't see an unlisted app, so prepare the last listed commit here, pinned like a Store Get.
            try:
                return private.prepare(c.runtipi_root, STORE, rec["repo"], source="standard", source_pin={
                    "id": rec["id"], "repo": rec["repo"], "commit": rec["install"]["commit"]})
            except private.PrivateError as pe:
                raise SystemExit(f"{ref}: the index's last listed release could not be prepared: {pe}") from None
        return rec
    except index.IndexError_ as e:
        repo = ref if "/" in ref else slots.repo_for(ref)
        if not repo:
            raise
        try:
            rec = private.prepare(c.runtipi_root, STORE, repo.removeprefix("https://github.com/"))
        except private.PrivateError as pe:
            raise SystemExit(f"{ref}: not in the public index ({e}); private install failed: {pe}") from None
        print(f"{rec['id']}: installing from private repo {rec['repo']} (only boxes with access can do this)", file=sys.stderr)
        return rec


def uninstall(c: Config, app_id: str, force: bool = False, delete_data: bool = False) -> dict:
    """Remove an app. Its data (`app-data/<store>/<id>/data` and `volumes`) stays and a reinstall finds it again
    (#1137, #1404, keep_data);
    only `delete_data` (`wam uninstall <id> --delete-data`) deletes it."""
    from . import keep_data
    rt = c.runtipi()
    if not force:
        empty = slots.blocks_uninstall(write_registry(c, rt), app_id)
        if empty:
            raise SystemExit(f"{app_id} is the only app in required spot(s) {', '.join(empty)}; install another app that "
                             f"provides it first (or pass --force)")
    urn = f"{app_id}:{STORE}"
    data = "deleted" if delete_data else "none"
    if app_id in installed_ids(rt):
        aside = False
        if delete_data:
            _keep_step(keep_data.drop_aside, app_id)
        else:
            _keep_step(keep_data.put_back, app_id)    # an earlier uninstall that ended while Runtipi still ran
            aside = _keep_step(keep_data.put_aside, app_id)
        status = "unknown"
        try:
            rt.uninstall(urn)
            status = rt.wait_status(urn, {"missing"}, timeout=300)
        finally:
            if aside:
                if status in keep_data.SETTLED or status == "unknown" and _settled(rt, urn):
                    _keep_step(keep_data.put_back, app_id)
                    data = "kept"
                else:
                    data = "kept aside"
                    print(f"note: {app_id} was still uninstalling; its data waits in {keep_data.where(STORE, app_id)} "
                          f"and goes back on the next `wam install {app_id}`", file=sys.stderr)
    elif delete_data:   # removed earlier with its data kept: delete that now
        _keep_step(keep_data.drop_aside, app_id)
        _keep_step(keep_data.drop_retained, app_id)
    elif _keep_step(keep_data.waiting, app_id, quiet=True):
        data = "kept aside"
    try:   # a removed agent-build preview leaves no marker (wizard-ux#2310); unsure whether it is gone: keep it
        gone = app_id not in installed_ids(rt)
    except Exception:  # noqa: BLE001
        gone = False
    if gone:
        from . import agent_builds, stock_private
        agent_builds.drop_preview(c, app_id)
        stock_private.forget(c.home, app_id)
    net = network_step(c, rt)   # its links go away; its override block is removed so a reinstall starts clean
    reg = write_registry(c, rt)
    return {"id": app_id, "removed": True, "data": data, "installed": [a["id"] for a in reg["apps"]],
            "networks": _net_brief(net)}


def _keep_back(app_id: str) -> None:
    from . import keep_data
    if _keep_step(keep_data.waiting, app_id, quiet=True):
        try:
            keep_data.put_back(STORE, app_id)
            print(f"{app_id}: found its earlier data again", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - never lose it; the install goes on and the copy stays aside
            print(f"note: {app_id}'s earlier data stays in {keep_data.where(STORE, app_id)} ({e})",
                  file=sys.stderr)


def _keep_step(fn, app_id: str, quiet: bool = False):
    """One keep_data step. A step that fails stops the uninstall before Runtipi deletes anything."""
    from . import keep_data
    from .app_rename import RenameError
    try:
        return fn(STORE, app_id)
    except (keep_data.KeepError, RenameError, OSError, subprocess.SubprocessError) as e:
        if quiet:
            return False
        raise SystemExit(f"{app_id} not removed: could not keep its data ({e}). Nothing was deleted; "
                         f"`wam uninstall {app_id} --delete-data` removes it with its data") from None


def _settled(rt: "Runtipi", urn: str) -> bool:
    try:
        st = ((rt.app(urn) or {}).get("app") or {}).get("status") or "missing"
    except RuntipiError:
        st = "missing"
    except Exception:  # noqa: BLE001
        return False
    from . import keep_data
    return st in keep_data.SETTLED


BOOTSTRAP_RETRY_DELAY = 10


def install_with_retry(c: Config, app_id: str, given: dict[str, str] | None = None, wait: bool = True,
                       allow_host_access: bool = False) -> dict:
    """`wam install <app>` with the same single retry bootstrap gives defaults: a `compose up` whose image pull
    was cancelled mid-way makes the App Manager remove the app, and a second attempt on the same box succeeds
    (seen live 0.3.6 and on the 0.3.40 retained launch box). A second failure is raised unchanged."""
    kw = {"allow_host_access": True} if allow_host_access else {}
    try:
        return install(c, app_id, given, wait=wait, **kw)
    except SystemExit as e:
        if "install failed" not in str(e):
            raise
        time.sleep(BOOTSTRAP_RETRY_DELAY)
        print(f"retrying {app_id} once", file=sys.stderr)
        return install(c, app_id, given, wait=wait, **kw)


def cli_install_links(c: Config, res: dict, publish=None) -> dict:
    """After `wam install`, publish links the same way Store install does (store_install._links), so a connected box
    needs no manual `wam links` (#400). Always on: a bug fix, no feature switch.
    Only after a good install, and best effort: a links error never fails the install."""
    if res.get("status") not in ("running", "stopped", "already installed"):
        return res
    if publish is None:
        from .store_install import _links as publish
    publish(c)   # best effort: never fails the install
    return {**res, "links": "refreshed"}


def hand_overrides_step(c: Config, rt: Runtipi, dry_run: bool = False) -> list[dict]:
    """Retire box overrides written by hand (wam/hand_overrides.py, wizard-os#805; on a standard box every other one
    too, wam/hand_retire.py, #1919). Never fails the caller."""
    from . import hand_overrides, hand_retire
    try:
        out = hand_overrides.retire(c.runtipi_root, STORE, rt, c.home, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001 - an installer run never stops on this step
        print(f"WARNING: hand-written overrides not checked: {e}", file=sys.stderr)
        out = []
    try:   # an app whose own step did not finish keeps its override until that step does
        waiting = {r.get("app") for r in out if r.get("would") or r.get("skipped") or r.get("error")}
        out = out + hand_retire.retire(c, rt, STORE, waiting, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001
        print(f"WARNING: hand-written overrides not retired: {e}", file=sys.stderr)
    # #1582: what stays is listed; a dry run already names the ones it retires
    skip = {r.get("app") for r in out if r.get("would")} if dry_run else set()
    try:
        return out + hand_overrides.report(c.runtipi_root, STORE, skip, c.home)
    except Exception as e:  # noqa: BLE001
        print(f"WARNING: hand-written overrides not listed: {e}", file=sys.stderr)
        return out


def bootstrap(c: Config) -> dict:
    """Fill every empty parking spot with its default app. Spots that already hold any provider are left alone."""
    global _BOUNDARY_QUIET
    _BOUNDARY_QUIET = True   # WAM#1043: the run checks every app window once at its end, not after each install
    try:
        return _bootstrap(c)
    finally:
        _BOUNDARY_QUIET = False


def _bootstrap(c: Config) -> dict:
    release_pins.load()
    rt = c.runtipi()
    before = _installed_or_none(rt)
    mode = settle_connection_mode(c, rt)   # before anything is installed: a new box has only Wizard's own apps
    boundary = settle_browser_boundary(c, rt)   # wizard-os#133: a new box starts with the browser boundary on
    left = finish_alongside_off(c, rt)   # #1839: before anything joins the Agent Service's networks
    reg = write_registry(c, rt)
    done, failed = [], {}
    for app_id in slots.to_install(reg):
        try:
            done.append(install(c, app_id)["id"])
        except (SystemExit, RuntimeError, RuntipiError, index.IndexError_) as e:
            failed[app_id] = str(e)[:200]
    # One retry for apps the App Manager removed after a failed `compose up` (seen live: a pull cancelled mid-way
    # on a fresh box); a second attempt on the same box then succeeded. Anything failing twice is reported.
    for app_id in [a for a in list(failed) if "install failed" in failed[a]]:
        time.sleep(BOOTSTRAP_RETRY_DELAY)
        try:
            print(f"retrying {app_id} once", file=sys.stderr)
            done.append(install(c, app_id)["id"])
            del failed[app_id]
        except (SystemExit, RuntimeError, RuntipiError, index.IndexError_) as e:
            failed[app_id] = str(e)[:200]
    fresh = fresh_install_apps(c, rt, before, done)   # WAM#1279: after the defaults (Tinfoil reads the agent's login)
    hand = hand_overrides_step(c, rt)   # before the release moves apps: they start without the hand edits (#805)
    updated = release_updates(c, rt, failed)
    try:
        share_agent_key(c, rt)
    except (SystemExit, RuntimeError, RuntipiError, OSError) as e:
        failed.setdefault("wizard-agent-service", f"does not have the agent's API key yet: {e}"[:200])
    dash = None
    try:
        dash = standard_dashboard(c, rt)   # #1921: also heals a box that switched before this existed
    except (RuntimeError, RuntipiError, OSError) as e:
        print(f"note: the apps' agent address was not checked ({str(e)[:160]})", file=sys.stderr)
    for app_id, why in ((dash or {}).get("errors") or {}).items():
        failed.setdefault(app_id, why)
    for app_id, why in ((left or {}).get("errors") or {}).items():
        failed.setdefault(app_id, f"not switched out of alongside mode: {why}"[:200])
    from . import root_origin
    readdressed = root_origin.heal(c, rt)   # #1923, wizard-os#2030: apps whose saved list lacks the root address
    relink_fresh_agent(c, rt)
    runtime = switched_agent_runtime(c, rt)   # #1917: after the release moved the Agent Service it is wired to
    if mode and mode.get("notice") == "pending":   # Notifications may have been installed just now
        settle_connection_mode(c, rt)
    net = network_step(c, rt)   # every installer run (fresh or upgrade) converts/repairs the app networks
    # wizard-os#133: a box that already ran Wizard follows one release later, once the release moved its shell
    new_box = bool(boundary)
    write_registry(c, rt)   # WAM#1043: the app check reads apps.json; this run's installs and updates must be in it
    boundary = boundary or settle_existing_browser_boundary(c, rt, before)
    # WAM#1043: a box the installer switched on (just now, or by an earlier release) keeps it only while every app
    # window opens inside it
    auto = settle_auto_browser_boundary(c, rt, new_box)
    if auto:
        boundary = {**(boundary or {}), **auto}
    reg = write_registry(c, rt)
    old = host_leftovers.step(c, rt)   # #1920: what a switch from alongside left on the host
    out = {"installed": done, "updated": updated, "failed": failed, "spots": slots.table(reg), "networks": _net_brief(net)}
    if hand:
        out["hand_overrides"] = hand
    if dash and dash["restarted"]:
        out["agent_dashboard"] = dash["restarted"]
    if old:
        out["host_leftovers"] = old
    if readdressed:
        out["root_address_corrected"] = readdressed
    if fresh:
        out["fresh_install_apps"] = fresh
    if runtime:
        out["agent_runtime"] = runtime
    if mode:
        out["connection_mode"] = mode
    if boundary:
        out["browser_boundary"] = boundary
    return out


def fresh_install_apps(c: Config, rt, before, done=(), decide: bool = True) -> dict | None:
    """WAM#1279: a new box also gets defaults.json `fresh_install` apps (Tinfoil) from the App Store, once, so Welcome
    finds them installed (wam/fresh_apps.py). Its failures are notes, never a failed or degraded install: Welcome and
    the Store still install them on a tap. Never fails the installer.
    `before` unknown (the first inventory failed): what is installed now minus what this run installed (`done`).
    `decide=False` (the hourly catch-up): a box with no record yet is left to its installer (WAM#1739)."""
    from . import fresh_apps
    try:
        if before is None:
            before = _installed_or_none(rt)
            before = None if before is None else before - set(done)
        defaults = slots.load_defaults()
        core = {d.get("app") for s, d in defaults.items() if s in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT)}
        core.add(alongside.LEGACY_BUNDLE)
        shipped = {(v or {}).get("app") for v in defaults.values()}
        out = fresh_apps.run(c.home, before, core - {None}, shipped - {None},
                             lambda ref: install(c, ref), lambda: installed_ids(rt), decide=decide)
    except Exception as e:  # noqa: BLE001
        print(f"note: fresh-install apps not checked ({str(e)[:160]}); the next installer run tries again",
              file=sys.stderr)
        return None
    given = address_fresh_apps(c, rt)
    if given:
        out = {**(out or {}), "address_given": given}
    return out


def fresh_apps_now(c: Config | None = None) -> dict | None:
    """`wam fresh-apps` (WAM#1281): install the fresh-install apps due on this box now, outside an installer run
    (an `every_box` row, e.g. Messenger, catching up a box whose record predates it).
    WAM#1739: the hourly tick can fire while a new box's installer is still running; deciding then saw the shell
    already installed, recorded "not a new box" and so the installer never put Tinfoil on it. Until the installer
    has finished once on this box, the catch-up decides nothing and the installer decides itself."""
    from . import fresh_apps
    c = c or Config()
    return fresh_install_apps(c, c.runtipi(), None, decide=fresh_apps.installer_finished(c.home))


def address_fresh_apps(c: Config, rt=None) -> list[str]:
    """WAM#1279: the installer installs Tinfoil before the owner signs the box in to Tailscale, so it got no Wizard
    address to trust (WIZARD_TRUSTED_HOSTS empty) and its sign-in page in Welcome answered "Untrusted host.". Every
    installer run and `wam links` (both run once the box is signed in) give the installed fresh-install apps the
    hosts and owner login a Store install would give them now, and restart only an app that changed. Only adds hosts
    (keep_trusted_hosts), writes an owner login only where none is set. Never fails the caller.
    Returns the ids of the apps that changed (only ids: their env holds secrets, never echo it)."""
    from . import fresh_apps
    try:
        if not fresh_apps.done(c.home):
            return []
        rt = rt or c.runtipi()
        ids = sorted(fresh_apps.done(c.home) & set(installed_ids(rt)))
    except Exception:  # noqa: BLE001 - nothing to read: nothing to change
        return []
    changed = []
    for app_id in ids:
        try:
            wrote = keep_trusted_hosts(c, app_id)
            owner = backfill_owner_login(c, app_id)
        except Exception as e:  # noqa: BLE001
            print(f"note: trusted hosts not given to {app_id} ({str(e)[:120]}); the next installer run tries again",
                  file=sys.stderr)
            continue
        if wrote or owner:
            changed.append(app_id)
    if changed:
        recreate_apps(c, rt, changed)   # a stopped app picks it up on its next start
    return changed


def settle_browser_boundary(c: Config, rt) -> dict | None:
    """wizard-os#133 (Miguel, 23 Nov): a new box starts with the browser boundary on; a box that already runs Wizard,
    or whose owner chose, is left as it is (browser_boundary.settle_new_box). `wam bootstrap` then restarts `wam serve`
    (restart_serve), so the App Manager's own routes follow. Never fails the installer."""
    from . import browser_boundary as bb
    try:
        defaults = slots.load_defaults()
        core = {d.get("app") for s, d in defaults.items() if s in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT)}
        core.add(alongside.LEGACY_BUNDLE)
        shipped = {(v or {}).get("app") for v in defaults.values()}
        return bb.settle_new_box(c.home, installed_ids(rt), core - {None}, shipped - {None})
    except Exception as e:  # noqa: BLE001
        print(f"note: browser boundary left off ({str(e)[:160]}); `wam browser-boundary on` turns it on",
              file=sys.stderr)
        return None


def _installed_or_none(rt) -> set | None:
    try:
        return set(installed_ids(rt))
    except Exception:  # noqa: BLE001 - only the browser boundary step reads it, and it then changes nothing
        return None


def _on_release_commit(c: Config, app_ids) -> bool:
    """Every given app is installed from the release's own source commit (release-pins.json default_apps)."""
    rows = {(r or {}).get("app"): r for r in ((release_pins.load() or {}).get("default_apps") or {}).values()}
    for app_id in app_ids:
        want = (rows.get(app_id) or {}).get("commit")
        try:
            have = (c.runtipi_root / "apps" / STORE / app_id / ".wizard-commit").read_text().strip()
        except OSError:
            return False
        if not want or have != want:
            return False
    return True


def settle_existing_browser_boundary(c: Config, rt, before) -> dict | None:
    """wizard-os#133 (Miguel, 23 Nov, option A): a box that already ran Wizard turns the browser boundary on one
    release after new boxes did, at the end of an installer run, once its shell and Agent Service are on the release
    (browser_boundary.existing_box_reason). Like `wam browser-boundary on`: token, blocks, the two apps recreated;
    `wam bootstrap` then restarts `wam serve`. An owner's choice is never changed; `wam browser-boundary off` is the way
    back. Never fails the installer."""
    from . import browser_boundary as bb
    if before is None:
        return None
    try:
        defaults = slots.load_defaults()
        core = {d.get("app") for s, d in defaults.items() if s in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT)} - {None}
        apps = sorted(_alongside_apps(c, rt))
        if not apps:
            return None
        why_not = bb.existing_box_reason(c.home, before, core, alongside.LEGACY_BUNDLE,
                                         _on_release_commit(c, [a for a in apps if a in core]),
                                         mac=bb.mac_guest() and not bb.mac_host_sends_token())
        if why_not:
            return None
        from . import boundary_apps
        found = boundary_app_check(c)
        held = boundary_apps.reason(found)
        if held:   # WAM#1043: an app that would open blank keeps the whole box off; the next installer run retries
            bb.hold(c.home, held, [b["name"] for b in found["blank"]])
            print(f"note: browser boundary left off: {held}", file=sys.stderr)
            return {"on": False, "held": held, "apps": found["blank"]}
        # A Mac guest switched on before its owner finished setup never opened apps the old way: a new box, so its
        # Inbox gets no "Apps now open in a sealed window" (the disk image is built with the boundary off, WAM#1280).
        why = "new box" if bb.mac_guest() and not bb.mac_setup_done() else "existing box"
        res = bb.set_box(c.home, c.runtipi_root, STORE, apps, True, why=why)
        bb.note_state(c.home, checked=int(time.time()))
        out = {"on": True, "why": why}
        if res["changed"]:
            out["restart"] = recreate_apps(c, rt, res["changed"])
        out["told"] = tell_boundary_on(c)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"note: browser boundary left off ({str(e)[:160]}); `wam browser-boundary on` turns it on",
              file=sys.stderr)
        return None


_BOUNDARY_QUIET = False   # set while `wam bootstrap` runs: it checks every app window once, at its end
# Owner-facing words: plain, never a command (WAM#1280). The agent finds `wam browser-boundary off` in `wam --help`;
# the owner only needs to know who to ask.
BOUNDARY_ON_NOTE = ("Apps now open in a sealed window",
                    "Your Wizard now opens each app in its own sealed window, so an app can't act as you anywhere else "
                    "in Wizard. Every app on this Wizard was checked and opens in it. If an app ever looks blank, tell "
                    "your Wizard and it can switch the sealed windows off, so apps open the old way again.")


def _boundary_core(c: Config) -> set:
    """The shell, the Agent Service and the pre-split bundle: the top window and its service, never an app frame."""
    defaults = slots.load_defaults()
    core = {d.get("app") for s, d in defaults.items() if s in (alongside.SHELL_SLOT, alongside.SERVICE_SLOT)}
    return (core | {alongside.LEGACY_BUNDLE, "wizard-ux", "wizard-agent-service"}) - {None}


def boundary_app_check(c: Config, only=None, wait_s: float = 0) -> dict:
    """Which installed app windows would open blank in a sandboxed frame (wam/boundary_apps.py, WAM#1043)."""
    from . import boundary_apps
    return boundary_apps.check(c.home, c.runtipi_root, skip=_boundary_core(c), only=only, wait_s=wait_s)


def tell_boundary_on(c: Config) -> bool:
    """Once, in plain words, with the way back (WAM#1043). Retried on later installer runs until Notifications took it.
    Only a box that ran Wizard before it was switched on hears it: a box the installer switched on as a new box has no
    "before" to compare to, so it is recorded as told without a note (WAM#1280)."""
    from . import app_updates, browser_boundary as bb
    st = bb.state(c.home)
    if st.get("told"):
        return True
    if st.get("why") == "new box":
        bb.note_state(c.home, told=True)
        return True
    if app_updates._notify(c, *BOUNDARY_ON_NOTE, required=True):
        bb.note_state(c.home, told=True)
        return True
    return False


def settle_auto_browser_boundary(c: Config, rt, new_box: bool = False) -> dict | None:
    """WAM#1043: a box the installer switched on by itself (a new box this run, or `new box` / `existing box` from
    an earlier release that never checked its apps) is checked once its apps are in. An app that would open blank
    switches it back off (blocks removed, the shell and the Agent Service recreated), with the reason held for
    `wam doctor` and nothing recorded as a choice, so the next installer run tries again. An owner's own choice is
    never touched. Never fails the installer."""
    from . import app_updates, boundary_apps, browser_boundary as bb
    try:
        if not bb.automatic(c.home):
            return None
        st = bb.state(c.home)
        if st.get("checked"):
            tell_boundary_on(c)
            return None
        found = boundary_app_check(c, wait_s=90 if new_box else 20)   # apps installed just now may still start
        held = boundary_apps.reason(found)
        if not held:
            # an app whose page did not answer yet (stopped or still starting) was not checked: leave the box
            # unchecked so the next installer run asks it again, instead of counting it as passing
            if not any(u.get("down") for u in found.get("unchecked", ())):
                bb.note_state(c.home, checked=int(time.time()))
            tell_boundary_on(c)
            return None
        apps = sorted(_alongside_apps(c, rt))
        res = bb.set_box(c.home, c.runtipi_root, STORE, apps, False)
        bb.forget_choice(c.home)
        bb.hold(c.home, held, [b["name"] for b in found["blank"]])
        print(f"note: browser boundary switched back off: {held}", file=sys.stderr)
        out = {"on": False, "switched_off": True, "held": held, "apps": found["blank"]}
        if res["changed"]:
            out["restart"] = recreate_apps(c, rt, res["changed"])
        if not new_box:   # it was on before this update: say why apps work again
            names = ", ".join(b["name"] for b in found["blank"])
            app_updates._notify(c, "Apps open the old way again",
                                f"{names} could not open in Wizard's sealed app windows, so your Wizard opens apps "
                                "the old way again. It switches the sealed windows back on by itself once every app "
                                "opens in them.")
        return out
    except Exception as e:  # noqa: BLE001
        print(f"note: browser boundary apps not checked ({str(e)[:160]})", file=sys.stderr)
        return None


def boundary_after_app(c: Config, app_id: str, verb: str = "installed") -> dict | None:
    """WAM#1043: an app installed or updated on a box with the boundary on is checked; one that would open blank is
    named in the result and in one Notifications line with the way back. It never switches the boundary off by
    itself (an app must not be able to lower the wall by failing on purpose). Never fails the install or update."""
    from . import app_updates, browser_boundary as bb
    try:
        if _BOUNDARY_QUIET or not bb.box_on(c.home) or app_id in _boundary_core(c):
            return None
        found = boundary_app_check(c, only={app_id}, wait_s=30)
    except Exception as e:  # noqa: BLE001
        print(f"note: {app_id} not checked against the browser boundary ({str(e)[:120]})", file=sys.stderr)
        return None
    if not found["blank"]:
        return None
    b = found["blank"][0]
    print(f"WARNING: {b['name']} may open blank: {b['why']}. `wam browser-boundary off` opens apps the old way.",
          file=sys.stderr)
    app_updates._notify(c, f"{b['name']} may open blank",
                        f"{b['name']} was {verb}, but its page doesn't load inside Wizard's sealed app windows, so it "
                        "may open as a blank window until its maker fixes it. If you need it meanwhile, tell your "
                        "Wizard and it can switch the sealed windows off, so apps open the old way again.")
    return {"opens_blank": True, "why": b["why"], "way_back": "wam browser-boundary off"}


def relink_fresh_agent(c: Config, rt) -> dict | None:
    """Every installer run on a fresh box: bring an existing agent's link up to this App Manager (e.g. the wizard-os
    plugin the ChatGPT app signs in through, added after the box was installed). Idempotent: an agent already linked
    is not restarted. Never fails the installer."""
    try:
        if alongside.load(c.home) or not {"hermes-agent", "wizard-agent-service"} <= installed_ids(rt):
            return None
        from .agent_link import link as agent_link
        return plugin_note(agent_link(c, STORE))
    except Exception as e:  # noqa: BLE001
        print(f"note: agent not linked to the app gateway ({str(e)[:160]}); run `wam agent-link`", file=sys.stderr)
        return None


def plugin_note(out: dict) -> dict:
    """A link whose wizard-os plugin could not be installed (e.g. GitHub unreachable) still links the gateway; say so,
    or the ChatGPT app keeps answering "can't add sign-ins" with nothing on screen explaining why."""
    if isinstance(out, dict) and out.get("plugin_error"):
        print(f"note: the agent's wizard-os plugin is not installed ({out['plugin_error'][:160]}); the ChatGPT app "
              "can't add sign-ins until it is: run `wam agent-link`", file=sys.stderr)
    return out


def settle_connection_mode(c: Config, rt) -> dict | None:
    """Upgrade safety for app isolation (network.settle_mode): once per box, an existing box whose owner never chose
    keeps its apps connected (open), a new box starts with apps kept apart (declared). Never fails the installer."""
    from . import network, app_updates
    try:
        installed = installed_ids(rt)
        defaults = {(v or {}).get("app") for v in slots.load_defaults().values()} - {None}
        return network.settle_mode(c, rt, installed, defaults,
                                   notify=lambda title, msg: app_updates._notify(c, title, msg, required=True))
    except Exception as e:  # noqa: BLE001
        print(f"note: connection mode not settled ({str(e)[:160]}); it is tried again on the next installer run",
              file=sys.stderr)
        return None


def release_updates(c: Config, rt: Runtipi, failed: dict, only: set[str] | None = None) -> list[str]:
    """Move installed release defaults to the release's source commit on an upgrade rerun.

    A release-installed default is locked to its commit (`.wizard-selection`), so filling empty spots alone left
    e.g. Files on the 0.3.12 commit after an upgrade to 0.3.13+, and the read-back failed its source check.
    Only apps installed from the release's own repo are moved; anything else the owner chose stays.
    `only` limits it to those apps (the quick shell update must never touch another default the owner moved).
    """
    from . import stock_runtipi
    if stock_runtipi.on(getattr(c, "home", None)):   # wizard-os#822: the stock store carries the release's commits
        return stock_release_updates(c, rt, failed, only)
    doc = release_pins.load() or {}
    if not doc.get("default_apps"):
        return []
    have = installed_ids(rt)
    out = []
    promotion = None
    for row in (doc.get("default_apps") or {}).values():
        if not row or not row.get("commit") or row.get("app") not in have:
            continue
        if only is not None and row.get("app") not in only:
            continue
        app_id = row["app"]
        live = c.runtipi_root / "apps" / STORE / app_id
        if app_id == 'hermes-agent':
            from . import hermes_promotion
            # #1185/#1210: a release pinning the lock's approved promotion moves Hermes on every channel without an
            # operator's WIZARD_HERMES_PROMOTION; otherwise only that explicit opt-in does.
            promotion = hermes_promotion.due(c, doc)
            try:
                hermes_promotion.authorize(promotion)
            except (ValueError, OSError):
                continue  # independent Hermes pause; unrelated release defaults still update
        try:
            commit = (live / ".wizard-commit").read_text().strip()
            src = json.loads((live / ".wizard-source").read_text())
            source = src.get("repo")
        except (OSError, ValueError, AttributeError) as e:
            print(f"note: {app_id} not moved to the release's source: its install record can't be read "
                  f"({type(e).__name__})", file=sys.stderr)
            continue
        fetch_from = None
        if source != row["repo"]:
            from . import repo_moves
            if repo_moves.follow(c, app_id, want=row["repo"], release_default=True):
                pass   # the release pins the repo's new name after a GitHub move (#578)
            elif repo_moves.pinned_old_name(src, row["repo"]):
                fetch_from = source   # the box already follows the move, the release pins the old name (#1047)
            elif repo_moves.replaced_by_release(src, row):
                # wizard-os#1819: the release says its repo takes over from the one this box installed (a fork, not
                # a GitHub move). Record the new repo first, so every source check agrees, then update as usual.
                try:
                    repo_moves.rewrite(c.runtipi_root, STORE, app_id, source, {"repo": row["repo"]})
                except Exception as e:  # noqa: BLE001 - the old record stays; the next installer run tries again
                    print(f"note: {app_id} not moved to the release's source: its install record could not be "
                          f"changed from {source} to {row['repo']} ({type(e).__name__})", file=sys.stderr)
                    continue
                print(f"{app_id}: the release replaces {source} with {row['repo']}; updating from there",
                      file=sys.stderr)
            else:
                print(f"note: {app_id} not moved to the release's source {row['commit'][:12]}: the release pins "
                      f"{row['repo']} but this box installed it from {source}", file=sys.stderr)
                continue
        meta = registry.app_meta(c.runtipi_root, STORE, app_id)
        if commit == row["commit"] and (not row.get("index_version") or
                                          str((meta or {}).get("w", {}).get("version", "")) == row["index_version"]):
            continue
        if app_id == 'hermes-agent' and promotion:
            from . import hermes_promotion
            hermes_promotion.wait_for_work(c, promotion)   # first hop from an App Manager without widen() (Codex P1)
        try:
            print(f"updating {app_id} to the release's source {row['commit'][:12]}", file=sys.stderr)
            # prepares the pinned recipe (and its selection) in the store folder
            rec = resolve_any(c, app_id, pin_repo=fetch_from) if fetch_from else resolve_any(c, app_id)
            # Updates reuse the old saved form. Reconcile new required inputs using the SAME
            # shared-secret/default rules as install, without resetting any owner settings.
            urn = f"{app_id}:{STORE}"
            before = (rt.app(urn) or {}).get("app") or {}
            recipe = c.runtipi_root / "repos" / STORE / "apps" / app_id
            target_version = str(registry._front((recipe / "wizard.md").read_text()).get("version", ""))
            if row.get("index_version") and target_version != row["index_version"]:
                raise RuntimeError("prepared recipe version does not match the release pin")
            info = json.loads((recipe / "config.json").read_text())

            def fill(rt_, urn_, info=info, uses=rec.get("uses") or []):
                # runs inside app_update once the update is admitted, so a refused update changes nothing (#582)
                current = ((rt_.app(urn_) or {}).get("app") or {}).get("config") or {}
                form, missing = build_form(c, app_id, info, current, uses=uses)
                if missing:
                    return missing
                form = {**form, **current}  # preserve ports, exposure, credentials, and unknown saved fields
                if form != current:
                    rt_.req("PATCH", f"/app-lifecycle/{urn_}/update-config", form, timeout=120)
                return []
            res = (app_update(c, app_id, settings=fill, promotion=promotion) if app_id == 'hermes-agent' and promotion
                   else app_update(c, app_id, settings=fill))
            if res.get("error"):
                raise RuntimeError(res["error"])
            expected_status = 'running' if before.get('status') == 'running' or res.get('revived') else 'stopped'
            if res.get('status') != expected_status:
                raise RuntimeError("app update did not finish in its previous running/stopped state")
            # A failed queued update can roll back to running/stopped. That is NOT success.
            installed_commit = (live / ".wizard-commit").read_text().strip()
            installed_version = str(registry._front((live / "wizard.md").read_text()).get("version", ""))
            if installed_commit != row["commit"] or (row.get("index_version") and installed_version != row["index_version"]):
                raise RuntimeError("installed app does not match the release pin (update may have rolled back)")
            out.append(app_id)
        except (SystemExit, RuntimeError, RuntipiError, OSError, ValueError, yaml.YAMLError, private.PrivateError) as e:
            failed[app_id] = f"update to release source failed: {e}"[:200]
    return out


def stock_release_updates(c: Config, rt: Runtipi, failed: dict, only: set[str] | None = None) -> list[str]:
    """release_updates on a stock box (wizard-os#822). The generated store carries the For testers release's default
    apps at the release's commits (wizard-app-store scripts/stock-store), so an installer run moves every installed
    default whose store copy is newer (tipi_version) to it, through the same checked update path, and checks the
    commit afterwards. The store is pulled first so a rerun sees the newest release."""
    try:
        rt.pull()
    except Exception as e:  # noqa: BLE001 - an unreachable store still lets the installed apps run
        print(f"note: the Wizard store could not be refreshed ({str(e)[:120]}); defaults stay as they are",
              file=sys.stderr)
    have = set(installed_ids(rt))
    defaults = [d.get("app") for d in slots.load_defaults().values() if (d or {}).get("app")]

    def tipi(p: Path) -> int:
        try:
            return int(json.loads((p / "config.json").read_text()).get("tipi_version") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            return 0

    def _commit(p: Path) -> str:
        try:
            return (p / ".wizard-commit").read_text().strip()
        except OSError:
            return ""
    from . import release_image
    out = []
    promotion = None
    for app_id in dict.fromkeys(defaults):
        if app_id not in have or (only is not None and app_id not in only):
            continue
        store_copy = c.runtipi_root / "repos" / STORE / "apps" / app_id
        live = c.runtipi_root / "apps" / STORE / app_id
        # #1665: the store may lag the release: the release's shell/Agent Service image still moves an app whose
        # store copy is the one it runs (a store copy at another commit is never put in by this alone)
        pin_only = (tipi(store_copy) <= tipi(live) and _commit(store_copy) == _commit(live)
                    and release_image.pending(c.home, c.runtipi_root, STORE, app_id))
        if tipi(store_copy) <= tipi(live) and not pin_only:
            continue
        if app_id == "hermes-agent":
            from . import hermes_promotion
            try:   # #1185: only onto the approved recipe the release pins, never another store copy
                doc = release_pins.load() or {}
                agent = (doc.get("default_apps") or {}).get("agent") or {}
                promotion = (hermes_promotion.due(c, doc) if
                             (store_copy / ".wizard-commit").read_text().strip() == agent.get("commit") else None)
            except (OSError, ValueError):
                promotion = None
            try:
                hermes_promotion.authorize(promotion)
            except (ValueError, OSError):
                continue   # independent Hermes pause
        if app_id == "hermes-agent" and promotion:
            hermes_promotion.wait_for_work(c, promotion)
        try:
            want = (store_copy / ".wizard-commit").read_text().strip()
            print(f"moving {app_id} to the release's image" if pin_only else
                  f"updating {app_id} to the Wizard store's {want[:12]}", file=sys.stderr)
            rec = stock_record(c, app_id)
            urn = f"{app_id}:{STORE}"
            before = (rt.app(urn) or {}).get("app") or {}
            info = json.loads((store_copy / "config.json").read_text())

            def fill(rt_, urn_, info=info, uses=rec.get("uses") or []):
                current = ((rt_.app(urn_) or {}).get("app") or {}).get("config") or {}
                form, missing = build_form(c, app_id, info, current, uses=uses)
                if missing:
                    return missing
                form = {**form, **current}
                if form != current:
                    rt_.req("PATCH", f"/app-lifecycle/{urn_}/update-config", form, timeout=120)
                return []
            res = (app_update(c, app_id, settings=fill, promotion=promotion) if app_id == "hermes-agent" and promotion
                   else app_update(c, app_id, settings=fill))
            if res.get("error"):
                raise RuntimeError(res["error"])
            expected_status = 'running' if before.get('status') == 'running' or res.get('revived') else 'stopped'
            if res.get('status') != expected_status:
                raise RuntimeError("app update did not finish in its previous running/stopped state")
            if (live / ".wizard-commit").read_text().strip() != want:
                raise RuntimeError("installed app does not match the Wizard store (update may have rolled back)")
            out.append(app_id)
        except (SystemExit, RuntimeError, RuntipiError, OSError, ValueError, index.IndexError_) as e:
            failed[app_id] = f"update to the Wizard store failed: {e}"[:200]
    return out


def _app_container_states(urn: str) -> list[str]:
    """Docker states of the containers Runtipi labelled for one app (empty when they are all gone)."""
    from .agent_link import _docker
    p = subprocess.run(_docker() + ["ps", "-a", "--filter", f"label=runtipi.appurn={urn}", "--format", "{{.State}}"],
                       capture_output=True, text=True, timeout=30)
    if p.returncode:
        raise RuntimeError(f"docker ps failed: {(p.stderr or p.stdout).strip()[:160]}")
    return p.stdout.split()


def partly_running(urn: str, status: str | None) -> bool:
    """#1063: Runtipi records an app `running` only while EVERY container runs, so an app with one container up and
    another crash-looping (or stopped) is recorded `stopped`. Such an app was not stopped by its owner: any container
    running or restarting means it was meant to run. Docker unreadable: False (Runtipi's status is all there is)."""
    if status != "stopped":
        return False
    try:
        states = _app_container_states(urn)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False
    return any(s in ("running", "restarting") for s in states)


# #754: how long `wam recover` waits for Runtipi to answer and for an app that is still starting to settle. A fresh
# install runs recover right after bootstrap, while apps are still coming up on a busy box.
RECOVER_LIST_TRIES = 5
RECOVER_SETTLE_S = 90
STOCK_STRANDED_STATES = ("starting", "restarting", "updating")   # recover(): stock statuses a reboot can strand
STARTING_STATES = {"created", "restarting"}   # docker states of a container that is on its way up


def _recover_note(app_id: str, msg: str) -> None:
    print(f"wam recover: {app_id}: {msg}", file=sys.stderr, flush=True)


def _recover_states(urn: str, settle: float) -> list[str]:
    """Container states, waiting up to `settle` s while any container is still starting (#754: never race an app
    that is coming up anyway)."""
    deadline = time.time() + settle
    while True:
        states = _app_container_states(urn)
        if not (set(states) & STARTING_STATES) or time.time() >= deadline:
            return states
        time.sleep(3)


def _all_running(states: list[str]) -> bool:
    return bool(states) and all(s == "running" for s in states)


def _installed_with_retry(rt) -> list[dict]:
    """Runtipi's installed list; right after bootstrap the App Manager can be busy for a moment (#754)."""
    err = None
    for n in range(RECOVER_LIST_TRIES):
        try:
            return rt.installed()
        except (RuntipiError, OSError, ValueError) as e:
            err = e
            if n + 1 < RECOVER_LIST_TRIES:
                time.sleep(min(5 * (n + 1), 15))
    raise RuntimeError(f"the App Manager did not list the installed apps: {type(err).__name__}: {err}"[:300])


def recover(c: Config, running: list[str] | tuple[str, ...] = ()) -> dict:
    """wam#95: start installed apps whose containers are missing or not running while their records survive.
    Only the Wizard shell / Agent Service and the apps named in `running` (recorded running before this rerun) are
    started: an app the owner stopped stays stopped. Apps whose containers all run are left alone (healthy no-op).
    #754: every app it could not start is named with the reason (also on stderr, for the install log); an app that is
    still starting is waited for, and one that runs after all is not a failure. One app's error never fails the rest."""
    rt = c.runtipi()
    defaults = slots.load_defaults()
    core = [(defaults.get(s) or {}).get("app") for s in ("shell", "agent-service")]
    core = [a for a in core if a]
    installed = {}
    for row in _installed_with_retry(rt):
        urn = (row.get("info") or {}).get("urn") or ""
        if urn:
            installed[urn] = (row.get("app") or {}).get("status")
    want = [f"{a}:{STORE}" for a in core] + [u if ":" in u else f"{u}:{STORE}" for u in running]
    # #730: apps an earlier update left stopped (#711) were running before it; an app the owner stopped stays stopped
    from . import update_strand
    stranded = [u for u, st in installed.items() if u not in want and update_strand.stranded(c, u, st)]
    want += stranded
    # wizard-os#822: stock Runtipi never settles a status its queue left mid-way (the fork's status sync did), so an
    # app caught by a reboot while starting, restarting or updating keeps that status with its containers stopped.
    # It was meant to run: start it like an app recorded running. Stopping/uninstalling ones stay as they are.
    from . import stock_runtipi
    if stock_runtipi.on(getattr(c, "home", None)):
        want += [u for u, st in installed.items() if u not in want and st in STOCK_STRANDED_STATES]
    started, failed, skipped = [], {}, []
    for urn in dict.fromkeys(want):
        app_id = urn.split(":", 1)[0]
        if urn not in installed:
            skipped.append(app_id)
            continue
        states = []
        try:
            states = _recover_states(urn, RECOVER_SETTLE_S)
            if _all_running(states):
                continue
            _recover_note(app_id, f"containers {','.join(states) or 'missing'}: starting it")
            res = app_lifecycle(c, "start", urn)
            err = res.get("error")
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one app's error is reported, the others still start
            err = f"{type(e).__name__}: {e}"
        if not err:
            started.append(app_id)
            continue
        try:   # the start may have raced an app that came up on its own: running now is not a failure
            states = _recover_states(urn, RECOVER_SETTLE_S)
        except Exception as e:  # noqa: BLE001
            err += f" (container check failed: {e})"
        if _all_running(states):
            _recover_note(app_id, f"start reported '{err[:120]}', but its containers run now: counted as started")
            started.append(app_id)
            continue
        failed[app_id] = f"{err} [containers: {','.join(states) or 'none'}]"[:300]
        _recover_note(app_id, f"could not start: {failed[app_id]}")
    out = {"started": started, "failed": failed, "not_installed": skipped, "core": core}
    if started:
        try:
            write_registry(c, rt)
        except Exception as e:  # noqa: BLE001 - the apps run; `wam apps` / doctor rewrite the list
            out["registry_error"] = f"{type(e).__name__}: {e}"[:200]
            print(f"wam recover: apps.json not rewritten: {out['registry_error']}", file=sys.stderr, flush=True)
    if stranded:
        out["left_stopped_by_update"] = [u.split(":", 1)[0] for u in stranded]
    return out


def doctor_gateway_keys(c: Config, reg: dict) -> list[tuple[str, bool, str]]:
    """#387: flag apps with tools that the Agent Service's gateway holds no grant key for (read-only, always on)."""
    from . import gateway_keys
    row = gateway_keys.check(reg, c.home, c.runtipi_root)
    return [row] if row else []


def doctor_inbox_tokens(c: Config, reg: dict) -> list[tuple[str, bool, str]]:
    """#931: flag agent-inbox apps without their Agent Service app token (read-only), so a box where the token
    sync skips (no Service data folder found) no longer passes without anyone noticing."""
    from . import inbox_tokens
    try:
        row = inbox_tokens.check(reg, c.runtipi_root, c.home)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        row = (inbox_tokens.LABEL, None, str(e)[:160])
    return [row] if row else []


# The box rows of `wam doctor`; inside the agent's container they report NOT_APPLICABLE (ok None), not failures.
BOX_DOCTOR_ROWS = ("Wizard builder agent terminal reachability", "App Manager API reachable",
                   "Wizard store reads the index", "App Store lists index apps", "API is box-only",
                   "API token present (0600)", "apps.json written")


def container_doctor(c: Config) -> list[tuple[str, bool | None, str]]:
    """`wam doctor` in the stock agent's container (no box wam, no Runtipi): the bundle and the index are real checks;
    the App Manager's rows are not applicable there, and nothing is written or repaired."""
    from . import builder_bundle
    from .bundle_delegate import NOT_APPLICABLE
    hh = os.environ.get("HERMES_HOME")
    hh = Path(hh) if hh and (Path(hh) / "config.yaml").is_file() else None
    out = list(builder_bundle.health(c.home, hh, builder_bundle.RUNTIME + "/current/system-skills" if hh else None))
    try:
        n = len(index.search(c.index, ""))
        out.append(("index reachable", True, f"{c.index} ({n} apps on the first page)"))
    except Exception as e:  # noqa: BLE001
        out.append(("index reachable", False, str(e)[:200]))
    out.extend((label, None, NOT_APPLICABLE) for label in BOX_DOCTOR_ROWS)
    return out


def doctor_backup_main_agent(c: Config) -> tuple[str, bool | None, str] | None:
    """With backups set up: does the backup include the box's main agent? A box that predates alongside mode
    runs its Wizard on the host Hermes with no alongside.json, and the backup leaves that Hermes out (#885).
    A warning row (None), never a failure: switching the box to alongside mode is the owner's step."""
    from .backup import box as bbox
    try:
        cfg = json.loads((c.home / "backup.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict) or not cfg.get("target"):
        return None
    name = "Backup includes the main agent"
    st = alongside.load(c.home)
    if st and (st.get("agent") or {}).get("hermes_home"):
        return (name, True, f"the host Hermes at {st['agent']['hermes_home']} (alongside.json)")
    # the same rule as the capture (Box.agents): the main app counts only when Runtipi lists it as installed
    try:
        urns = {(r.get("info") or {}).get("urn") for r in c.runtipi().installed()}
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        return (name, None, f"cannot tell: App Manager API not reachable ({str(e)[:80]})")
    if f"{bbox.MAIN_APP}:{STORE}" in urns:
        return (name, True, f"the {bbox.MAIN_APP} app")
    left = bbox.host_main_agent_home(os.environ)
    return (name, None, bbox.main_agent_warning(left)) if left else None


def doctor(c: Config, fix: bool = False) -> list[tuple[str, bool | None, str]]:
    from .bundle_delegate import in_agent_container
    if in_agent_container():
        return container_doctor(c)
    out = []
    from . import builder_bundle
    if fix:
        try:
            builder_bundle.install(c.home)
            if not alongside.load(c.home) and os.environ.get('WIZARD_MODE') != 'alongside':
                builder_bundle.fresh(c)
        except (OSError, ValueError) as e:
            out.append(("Wizard builder repair", False, str(e)))
    al = alongside.load(c.home)
    hh = Path(al['agent']['hermes_home']) if al else c.runtipi_root / 'app-data' / STORE / 'hermes-agent/data'
    runtime = None if al else builder_bundle.RUNTIME + '/current/system-skills'
    out.extend(builder_bundle.health(c.home, hh, runtime))
    if not al:
        out.extend(builder_bundle.runtime_health(c))
    try:   # WAM#1165: the App Manager container itself (every install, start and stop needs it)
        from . import runtipi_up
        row = runtipi_up.doctor_row()
        if row and row[1] is False and fix:
            res = runtipi_up.start(c.home, c.runtipi_root)
            row = runtipi_up.doctor_row() or row
            if not res["ok"]:
                row = (row[0], False, res["detail"])
        if row:
            out.append(row)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("App installer (runtipi) is running", None, str(e)[:120]))
    try:
        rt = c.runtipi()
        rt.installed()
        out.append(("App Manager API reachable", True, rt.base))
        s = {x.get("slug"): x for x in rt.stores()}.get(STORE)
        ok = store_ok(c, s)
        if not ok and fix:
            ensure_store(c, rt)
            s = {x.get("slug"): x for x in rt.stores()}.get(STORE)
            ok = store_ok(c, s)
        out.append(("Wizard store reads the index", ok, (s or {}).get("url", "missing (wam install creates it)")))
        try:
            hits = rt.req("GET", f"/marketplace/apps/search?pageSize=3&storeId={STORE}").get("data") or []
            out.append(("App Store lists index apps", bool(hits), f"{len(hits)} shown from a live index search"))
        except RuntipiError as e:
            out.append(("App Store lists index apps", False, str(e)[:160]))
    except Exception as e:  # noqa: BLE001
        out.append(("App Manager API reachable", False, str(e)[:200]))
    try:
        n = len(index.search(c.index, ""))
        out.append(("index reachable", True, f"{c.index} ({n} apps on the first page)"))
    except Exception as e:  # noqa: BLE001
        out.append(("index reachable", False, str(e)[:200]))
    out.append(("API is box-only", c.bind in ("127.0.0.1", "::1", "localhost"), f"{c.bind}:{c.port}"))
    out.append(("API token present (0600)", c.token_file.is_file() and (c.token_file.stat().st_mode & 0o077) == 0, str(c.token_file)))
    regp = c.home / "apps.json"
    out.append(("apps.json written", regp.is_file(), str(regp)))
    from . import updates
    run = updates.install_state(c.home)  # also heals a stale running state and its lock (wizard-os#90)
    if run == "interrupted":
        out.append(("WizardOS update completed", False,
                    "the last install or update was interrupted before it finished; retry with "
                    "`wam updates --apply`, or `curl -fsSL https://aiwizards.com/os.sh | bash -s start`"))
    st = alongside.load(c.home)
    if st:
        a = st["agent"]
        out.append(("alongside: host Hermes API answers", alongside.api_up(a["origin"]), a["origin"]))
        out.append(("alongside: host Hermes has an API key", bool(alongside.api_key(Path(a["hermes_home"]))),
                    "API_SERVER_KEY in its .env (`wizard link` adds one if missing)"))
        apps = _alongside_apps(c)
        active = bool((st.get("service") or {}).get("active"))
        agent_side = next((x for x, r in apps.items() if r == ("service" if active else "bundle")),
                          "wizard-agent-service" if active else alongside.LEGACY_BUNDLE)
        ovr = c.runtipi_root / "user-config" / STORE / agent_side / "docker-compose.yml"
        label = "Agent Service" if apps.get(agent_side) == "service" else "shell"
        out.append((f"alongside: {label} points at the host Hermes", ovr.is_file() and a["origin"] in ovr.read_text(), str(ovr)))
        ux = next((x for x, r in apps.items() if r == "shell"), None)
        if ux and apps.get(agent_side) == "service":
            uo = c.runtipi_root / "user-config" / STORE / ux / "docker-compose.yml"
            want = f"http://127.0.0.1:{alongside.service_port(st)}"
            out.append(("alongside: shell points at the Agent Service", uo.is_file() and want in uo.read_text(), str(uo)))
        if st["shell"].get("share_history"):
            db = Path(a["hermes_home"]) / "state.db"
            readable = db.is_file() and os.access(db, os.R_OK) and os.stat(db).st_uid == os.getuid()
            out.append(("alongside: session history readable by the shell", readable,
                        f"{db} (shell runs as uid {a['uid']}, read-only; it can read every file in the Hermes home)"))
        elif st["shell"].get("share_sessions"):
            db = Path(a["hermes_home"]) / "state.db"
            text = ovr.read_text() if ovr.is_file() else ""
            mounted = alongside.session_db_mounted(text, agent_side)
            stale = alongside.stale_session_mounts(text, a["hermes_home"]) if mounted else []
            out.append(("alongside: session database shared read-only (no credentials)", mounted and db.is_file() and not stale,
                        f"{db} -> /hermes/state.db" if mounted and not stale else
                        f"Hermes replaced {', '.join(stale)} since the mount: remounted within a minute by "
                        f"{session_mounts.UNIT}.timer (now: `wam alongside --refresh-mounts`)" if stale else
                        f"not in the override yet: run `wam alongside` then `wam app update {agent_side}`"))
        else:
            out.append(("alongside: Hermes home not shared with the shell", True,
                        "chats over the Hermes API (opt in: wam alongside --share-sessions)"))
    try:   # #885: scheduled backups must not leave out a host Hermes main agent without saying so (warning only)
        row = doctor_backup_main_agent(c)
        if row:
            out.append(row)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("Backup includes the main agent", None, str(e)[:120]))
    if regp.is_file():
        out.extend(registry.slot_choices(json.loads(regp.read_text())))
        out.extend(doctor_gateway_keys(c, json.loads(regp.read_text())))
        out.extend(doctor_inbox_tokens(c, json.loads(regp.read_text())))
    try:   # wizard-os#1617 (DECISIONS #118): a cloud switch on with no owner flip is reported and switched off
        from . import cloud_switches
        out.append(cloud_switches.doctor_row(c.home))
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("Cloud switches are on only by the owner's choice (DECISIONS #118)", None, str(e)[:120]))
    try:   # WAM#1043: why the installer left the browser boundary off (apps that would open blank)
        from . import browser_boundary as _bb
        h = _bb.held(c.home)
        if h and not _bb.box_on(c.home):
            out.append(("Browser boundary (sealed app windows)", None, f"off: {h['why']}"))
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("Browser boundary (sealed app windows)", None, str(e)[:120]))
    try:   # WAM#1278: no box Tailscale = apps and the Store don't open (through another machine's Serve: shell only)
        from . import own_address
        row = own_address.doctor_row(c.home)
        if row:
            out.append(row)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append((own_address.ROW, None, str(e)[:120]))
    try:   # WAM#1683: an app page with no path on the Wizard's origin can't open in a Wizard window (Welcome sign-in)
        from . import links as _links
        row = _links.doctor_row(c.home)
        if row:
            out.append(row)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("App pages open inside Wizard windows", None, str(e)[:120]))
    try:   # wizard-calendar#138: an app whose route on the Wizard's address got lost can't open from a phone
        from . import app_routes
        row = app_routes.doctor_row(c.home)
        if row:
            out.append(row)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append((app_routes.ROW, None, str(e)[:120]))
    try:   # wizard-ux#1768: a phone update feed that falls behind, or a mirror that stopped running, shows here
        from . import phone_sync
        row = phone_sync.doctor_row(c.home, runtipi_root=c.runtipi_root)
        if row:
            out.append(row)
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("Phone update feed is current", None, str(e)[:120]))
    try:   # #1582: a hand-written override that replaces an app's code keeps released fixes off this box
        from . import hand_overrides
        out.append(hand_overrides.doctor_row(c.runtipi_root, STORE, c.home))
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("No hand-written app overrides", None, str(e)[:120]))
    row = host_leftovers.doctor_row(c.home)   # #1920: only on a box that switched from alongside to standard
    if row:
        out.append(row)
    try:
        from . import network
        rep = network.report(c)
        if not rep["apps"]:
            return out   # nothing installed: nothing to check
        bad = [f"{a['id']}: {d}" for a in rep["apps"] for d in a["drift"]]
        missing = [n["name"] for n in rep["networks"] if not n["exists"]]
        out.append(("app networks match the declared connections" if rep["enabled"] else
                    "app isolation is off (`wam network on`)", rep["enabled"] and rep["ok"],
                    "; ".join(bad + [f"missing network {m}" for m in missing])[:400] or
                    f"{len(rep['networks'])} networks; run `wam connections`" if rep["enabled"] else
                    "every app can reach every other app"))
    except Exception as e:  # noqa: BLE001
        out.append(("app networks readable", False, str(e)[:200]))
    try:   # wizard-os docs/APP_SWITCHES.md: every installed app serves the Try it switch contract (warning only)
        from . import app_switches
        gaps = app_switches.missing(c.home)
        out.append(("Installed apps serve Try it switches", None if gaps else True,
                    ("no endpoint: " + ", ".join(g["id"] for g in gaps[:12]) + (" …" if len(gaps) > 12 else "")
                     + " (wam check --installed)") if gaps else "every app with a page declares wizard.app-switches/1"))
    except Exception as e:  # noqa: BLE001 - a doctor row, never a crash
        out.append(("Installed apps serve Try it switches", None, str(e)[:120]))
    return out


# ---------------------------------------------------------------- HTTP API

class Handler(BaseHTTPRequestHandler):
    cfg: Config
    token: str

    def log_message(self, fmt, *args):  # noqa: D401
        sys.stderr.write("wam: " + (fmt % args) + "\n")

    def _json(self, code: int, obj) -> None:
        b = json.dumps(obj, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    FEATURE_SWITCHES = "/api/feature-switches"
    AGENT_RESTART = "/api/agent-restart"

    def _agent_restart(self, method: str):
        """GET: the waiting Agent Service restart (wam/graceful_restart, #642). POST {"action": "wait"|"now"|"cancel",
        "minutes": n}: the owner's answer when chats still run past the wait limit."""
        from . import graceful_restart as gr     # caller already passed _authorized()
        if method == "GET":
            return self._json(200, gr.status(self.cfg.home))
        b = self._body()
        try:
            return self._json(200, gr.choose(str(b.get("action", "")), b.get("minutes"), self.cfg.home))
        except ValueError as e:
            return self._json(409 if "no Agent Service restart" in str(e) else 400, {"error": str(e)})

    def _authorized(self) -> bool:
        got = self.headers.get("Authorization", "")
        if hmac.compare_digest(got.encode(), f"Bearer {self.token}".encode()):
            return True
        self._json(401, {"error": "send Authorization: Bearer <token from ~/.wizard-os/api-token>"})
        return False

    def _feature_switches(self, method: str):
        """GET/POST /api/feature-switches with the owner's token (wam/feature_switches). Browsers use the store
        listener's same-origin `_feature-switches` route instead (StoreHandler)."""
        from . import feature_switches as fs      # caller already passed _authorized()
        try:
            if method == "GET":
                return self._json(200, fs.listing())
            b = self._body()
            return self._json(200, fs.set_switch(b.get("id"), b.get("on"), by="owner"))
        except fs.SwitchError as e:
            return self._json(e.code, {"error": str(e)})

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    VIEW_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}

    def _view_file(self, name: str) -> None:
        """The App Manager views (wizard-views/: My Apps, Store, Resources, Connections) on the loopback API, e.g.
        http://127.0.0.1:7790/views/#connections. Only the flat, known file types in that folder are served."""
        root = Path(__file__).resolve().parent.parent / "wizard-views"
        f = root / name
        if "/" in name or name.startswith(".") or f.suffix not in self.VIEW_TYPES or not f.is_file():
            return self._json(404, {"error": "not found"})
        b = f.read_bytes()
        if name == "index.html":
            # This loopback API has only the Connections data (/api/connections). My Apps, the App Store and
            # Resources call Runtipi's /api and the Wizard front's /wizard/v1, which live on the shell/App Manager
            # origin, so the page served here is the Connections view alone (standalone.js reads data-only).
            b = b.replace(b'<body class="wux">', b'<body class="wux" data-only="connections">', 1)
        self.send_response(200)
        self.send_header("Content-Type", self.VIEW_TYPES[f.suffix])
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):  # noqa: N802
        c, u = self.cfg, urlparse(self.path)
        if u.path == "/healthz":
            return self._json(200, {"ok": True})
        if u.path == "/api/system/load":
            # Exact read-only numeric projection; never proxy arbitrary manager paths or credentials.
            from . import browser_boundary as bb, resources
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self._json(403, {"error": "cross_site_refused"})
            if why := bb.refusal(self.headers):   # wizard-os#133: off unless WIZARD_BROWSER_BOUNDARY=1
                return self._json(403, {"error": why})
            try:
                load = resources.read(c.runtipi(), getattr(c, "runtipi_root", None))
                try:   # the network load (wizard-ux#2174) is extra: without it the numbers above still answer
                    load.update(resources.net_load())
                except Exception:
                    pass
                return self._json(200, load)
            except Exception:
                return self._json(503, {"error": "server_resources_unavailable"})
        if u.path == "/api/system/devices":
            # The box's machines and saved Wizards (devices.py, wizard-os spec/DEVICES.md), the same contract as the
            # wizard-ux resources sidecar: only through Tailscale Serve (it sets the caller's login), never cross-site.
            # Owner only, like the Store listener: another tailnet user must not read this box's machines and Wizards.
            from . import devices, store_install as si
            who = (self.headers.get("Tailscale-User-Login") or "").strip().lower()
            if not who:
                return self._json(403, {"error": "private_access_required"})
            owner = si.owner_login().strip().lower()
            if not owner or who != owner:
                return self._json(403, {"error": "owner_only"})
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self._json(403, {"error": "cross_site_refused"})
            from . import browser_boundary as bb   # wizard-os#133: off unless WIZARD_BROWSER_BOUNDARY=1
            if why := bb.refusal(self.headers):
                return self._json(403, {"error": why})
            try:
                return self._json(200, devices.reader_for(c.home)())
            except Exception:
                return self._json(503, {"error": "devices_unavailable"})
        grant_match = re.fullmatch(r"/api/apps/([a-z0-9][a-z0-9-]{1,40})/proposed-grants", u.path)
        if grant_match:
            if not self._authorized(): return
            try:
                return self._json(200, c.runtipi().req("GET", f"/apps/{grant_match[1]}:wizardapps/proposed-grants"))
            except RuntipiError:
                return self._json(503, {"error": "grants_unavailable"})
        if u.path == "/api/apps":
            p = c.home / "apps.json"
            return self._json(200, json.loads(p.read_text()) if p.is_file() else {"apps": []})
        if u.path == "/api/search":
            q = parse_qs(u.query)
            try:
                return self._json(200, {"apps": index.search(c.index, (q.get("q") or [""])[0], category=(q.get("category") or [None])[0])})
            except index.IndexError_ as e:
                return self._json(502, {"error": str(e)})
        if u.path == "/api/slots":
            p = c.home / "apps.json"
            return self._json(200, {"spots": slots.table(json.loads(p.read_text()) if p.is_file() else {})})
        if u.path == "/api/updates":
            from . import updates
            return self._json(200, updates.status())
        if u.path == "/api/app-updates":
            from . import app_updates
            return self._json(200, app_updates.status(c))
        if u.path == "/api/connections":
            # Read-only, live: declared connections vs Docker's actual networks (the Connections view's data).
            from . import network
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self._json(403, {"error": "cross_site_refused"})
            return self._json(200, network.report(c))
        if u.path == "/views" or u.path.startswith("/views/"):
            return self._view_file(u.path.removeprefix("/views").lstrip("/") or "index.html")
        if u.path == "/api/doctor":
            return self._json(200, [{"check": n, "ok": ok, "detail": d} for n, ok, d in doctor(c)])
        if u.path == self.AGENT_RESTART:         # owner token only
            return self._agent_restart("GET") if self._authorized() else None
        if u.path == self.FEATURE_SWITCHES:      # owner token only
            return self._feature_switches("GET") if self._authorized() else None
        return self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            return
        c, path = self.cfg, urlparse(self.path).path
        if path == self.FEATURE_SWITCHES:
            return self._feature_switches("POST")
        if path == self.AGENT_RESTART:
            return self._agent_restart("POST")
        try:
            if path == "/api/install":
                b = self._body()
                return self._json(200, install(c, str(b.get("app", "")), {k: str(v) for k, v in (b.get("set") or {}).items()}))
            if path == "/api/bootstrap":
                return self._json(200, bootstrap(c))
            if path == "/api/registry":
                return self._json(200, write_registry(c))
            if path == "/api/updates":            # {"mode": "auto"|"ask"} or {"channel": "stable"|"latest"}
                from . import updates
                body = self._body()
                if set(body) == {"channel"}:
                    return self._json(200, updates.set_channel(str(body.get("channel", ""))))
                return self._json(200, updates.set_mode(str(body.get("mode", ""))))
            if path == "/api/app-updates":        # {"mode": "auto"|"ask"}, {"hold"|"unhold": id} or {"action": "apply"}
                from . import app_updates
                body = self._body()
                if body.get("action") == "apply":
                    return self._json(200, app_updates.start_detached())
                if body.get("hold") or body.get("unhold"):
                    return self._json(200, app_updates.hold(str(body.get("hold") or body.get("unhold")), bool(body.get("hold"))))
                return self._json(200, app_updates.set_mode(str(body.get("mode", ""))))
            if path == "/api/updates/apply":      # the Update button; {"force": true} is the only way on unpinned
                from . import updates
                return self._json(200, updates.apply(force=self._body().get("force") is True))
        except (RuntipiError, SystemExit, RuntimeError, index.IndexError_) as e:
            return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):  # noqa: N802
        if not self._authorized():
            return
        path = urlparse(self.path).path
        if path.startswith("/api/apps/"):
            try:
                return self._json(200, uninstall(self.cfg, path.split("/")[3]))
            except (RuntipiError, SystemExit, RuntimeError) as e:
                return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})


class StoreHandler(BaseHTTPRequestHandler):
    """Store Get on loopback :7791, served only to tailscaled (peer socket owned by root). The path is the app id
    (Serve strips the /wizard-os-home/store-install mount). Authorised by the owner's Tailscale identity."""
    cfg: Config

    def log_message(self, fmt, *args):  # noqa: D401
        sys.stderr.write("wam store: " + (fmt % args) + "\n")

    _json = Handler._json

    gateway = False   # GatewayStoreHandler: admitted by the gateway's proof header, not by tailscaled's peer uid

    def _go(self, method: str) -> None:
        from . import store_install as si
        c = self.cfg
        if self.gateway:
            if not si.gateway_proof_ok(self.headers, c.home):
                return self._json(403, {"error": "only reachable through the owner gateway"})
            if not si.gateway_path_ok(urlparse(self.path).path):
                return self._json(404, {"error": "not found"})
            origins = si.gateway_origins(c.home)
        else:
            if si.peer_uid(self.client_address[1]) != 0:
                return self._json(403, {"error": "only reachable through tailscale serve"})
            from . import store_routes
            ts = store_routes.host(c)   # links.json's host, else Tailscale's own (a sign-in after setup, WAM#1392)
            origins = si.served_origins(ts) if ts else set()
        owner = si.owner_login()
        if not owner and not self.gateway and si.mac_window(self.headers):
            # The Mac window before a Tailscale sign-in (try-wizard#296): its door names the Mac's local owner.
            owner, origins = si.MAC_WINDOW_OWNER, {si.MAC_WINDOW_ORIGIN}
        if method == "POST":
            why = si.check_request(self.headers, owner, origins)
            if why == "wrong origin" and not self.gateway:
                # WAM#1392: the Store routes are made at install; a box signed in to Tailscale later has none yet.
                # Publish them now (at most once a minute) and look again.
                from . import store_routes
                store_routes.heal(c, log=lambda m: print(m, file=sys.stderr))
                ts = store_routes.host(c)
                why = si.check_request(self.headers, owner, si.served_origins(ts) if ts else set())
        else:
            why = None if owner and (self.headers.get("Tailscale-User-Login") or "").lower() == owner.lower() else "owner only"
        if why:
            return self._json(403, {"error": why})
        app_id = urlparse(self.path).path.strip("/")
        if not self._static_asset(method, app_id):
            from . import browser_boundary as bb   # wizard-os#133: off unless WIZARD_BROWSER_BOUNDARY=1
            if why := bb.refusal(self.headers):
                return self._json(403, {"error": why})
        if app_id == "_connections" or app_id.startswith("_connections/"):   # the Connections view (connections_view.py)
            return self._connections(method, urlparse(self.path).path, parse_qs(urlparse(self.path).query))
        if app_id == UPDATES_PATH:   # Settings → Updates (app ids can't start with "_", so this never shadows one)
            return self._updates(method)
        if app_id == FEATURE_SWITCHES_PATH:   # the Tracker's Try it and Settings: same origin, owner only (as _updates)
            return self._feature_switches(method)
        if app_id == WITHDRAWN_SWITCHES_PATH:   # Settings › Try new features hides these at once (Miguel, 11 Dec 2026)
            if method != "GET":
                return self._json(405, {"error": "GET only"})
            from . import feature_switches as fs
            return self._json(200, {"withdrawn": fs.withdrawn_ids()})
        if app_id == SWITCH_FEEDBACK_PATH:   # the shell's wizard/try-feature-counts package (switch_feedback.record)
            return self._switch_feedback(method)
        if app_id == APP_UPDATES_PATH:   # Settings → About & updates → Apps (on for everyone, wizard-ux#1191)
            return self._app_updates(method)
        if app_id == APP_CHECKS_PATH:   # Settings → Schedules: the owner door for app checks (app_checks.py)
            return self._app_checks(method)
        if app_id == EXTERNAL_DRIVE_PATH:   # the chat's external drive card (external_drive.py)
            return self._external_drive(method)
        if app_id == BACKUP_HEALTH_PATH:   # Home → Resources → Health: backup rows (wizard-ux#1743)
            return self._backup_health(method)
        if app_id == DISK_PATH:   # Settings → Network & security: one plain disk encryption line (disk.py)
            if method != "GET":
                return self._json(405, {"error": "GET only"})
            from . import disk
            return self._json(200, disk.settings(c.home))
        if app_id == MAIN_COMPARE_PATH:   # Settings → About: how far this shell is from main (main_compare.py)
            if method != "GET":
                return self._json(405, {"error": "GET only"})
            from . import main_compare
            try:
                commit = (parse_qs(urlparse(self.path).query).get("commit") or [""])[0]
                return self._json(200, main_compare.compare(commit))
            except ValueError as e:
                return self._json(400, {"error": str(e)[:200]})
        if app_id.startswith('_views/'):
            return self._view_revert(method, app_id.removeprefix('_views/'))
        if app_id == '_slots/chats':
            return self._chats_default(method)
        if app_id.startswith('_start/'):   # Start a stopped app (store_start.py, #711)
            return self._start(method, app_id.removeprefix('_start/'))
        if app_id == '_remove' or app_id.startswith('_remove/'):   # Store "Remove app" (store_remove.py)
            return self._remove(method, app_id.removeprefix('_remove').lstrip('/'))
        if app_id == '_github' or app_id.startswith('_github/'):   # Store "Sign in to GitHub" (github_signin.py)
            return self._github(method, app_id.removeprefix('_github').lstrip('/'))
        if app_id.startswith('_host-access/'):   # the owner's own device accepts host access (host_access_gate.py)
            return self._host_access(method, app_id.removeprefix('_host-access/'))
        if app_id == '_previews' or app_id.startswith('_previews/'):   # agent builds running for a chat, not yet saved
            from . import agent_builds
            return self._previews(method, app_id.removeprefix('_previews').lstrip('/'))
        if app_id.startswith('_builds/'):   # #997: the Install sheet's read of what the agent built
            if method == 'GET':
                return self._builds(app_id.removeprefix('_builds/'))
        if app_id == '_recommended':
            from . import recommended
            if method == 'GET':
                return self._json(200, recommended.listing(c))
            return self._json(202, recommended.start(c))
        if method == "POST":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    return self._json(400, {"error": "invalid selection body size"})
                selection = json.loads(self.rfile.read(size))
                from . import store_selection
                if not si.ID.fullmatch(app_id):
                    raise ValueError("bad app id")
                selection = store_selection.resolve(c, app_id, selection)
                if selection.get('source') == 'build':   # #997: the same build again answers at once
                    from . import agent_builds
                    if agent_builds.current(c, selection):
                        return self._json(200, {"app": app_id, "state": "installed", "note": agent_builds.CURRENT,
                                                "sha256": selection["sha256"]})
                    try:   # changed since the link, failed check, host access: refused now, nothing installed
                        agent_builds.precheck(c, selection)
                    except agent_builds.BuildError as e:
                        return self._json(e.code, {"error": str(e)[:600]})
                from . import store_start
                busy = store_start.busy(c, app_id) if selection.get('operation') != 'install' else None
                if busy:   # #711: never a second update on top of one Runtipi still runs (a retry after a timeout)
                    return self._json(409, {"error": f"{app_id} is {busy}; wait for that to finish, then try again"})
                code, body = si.start(c, app_id, lambda c_, a: store_selection.execute(c_, a, selection),
                                      lambda: installed_ids(c.runtipi()), selection=selection)
            except (ValueError, OSError, index.IndexError_) as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001 - answer with the reason; a dropped connection shows as a bare 502
                sys.stderr.write(f"wam store: {app_id} selection failed: {type(e).__name__}: {e}\n")
                return self._json(500, {"error": f"The App Manager couldn't prepare this install ({type(e).__name__}). "
                                                 "Update Wizard and try again."})
        else:
            code, body = si.status(app_id)
        return self._json(code, body)

    def _previews(self, method: str, rest: str) -> None:
        """GET _previews: {previews: {id: {session, sha256, at}}}. POST _previews/<id>/save: the owner keeps it
        (agent_builds.save_preview). The owner gate in _go already ran."""
        from . import agent_builds
        try:
            if method == 'GET' and not rest:
                return self._json(200, {"previews": agent_builds.previews(self.cfg)})
            parts = rest.split('/')
            if method == 'POST' and len(parts) == 2 and parts[1] == 'save' and agent_builds.ID.fullmatch(parts[0]):
                out = agent_builds.save_preview(self.cfg, parts[0])
                try:
                    write_registry(self.cfg)
                except Exception:   # the list refreshes on its own; saving already happened
                    pass
                return self._json(200, out)
            return self._json(404, {"error": "not found"})
        except agent_builds.BuildError as e:
            return self._json(e.code, {"error": str(e)[:300]})
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})

    def _builds(self, build: str) -> None:
        """GET _builds/<id>: name, summary, version, source hash, check result and installed state of the app the
        owner's agent built (agent_builds.describe). Read-only; the owner gate in _go already ran."""
        from . import agent_builds
        try:
            return self._json(200, agent_builds.describe(self.cfg, build))
        except agent_builds.BuildError as e:
            return self._json(e.code, {"error": str(e)[:300]})
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})

    def _start(self, method: str, app: str) -> None:
        """POST _start/<app> {}: start a stopped app; GET _start/<app>: that job (store_start.py). The owner gate in
        _go already ran (check_request for the POST: owner, another device, the shell's origin, JSON)."""
        from . import store_start as ss
        if not ss.ID.fullmatch(app):
            return self._json(404, {"error": "not found"})
        if method == "GET":
            return self._json(*ss.status(app))
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 64:
                return self._json(400, {"error": "send {}"})
            return self._json(*ss.start(self.cfg, app, json.loads(self.rfile.read(size))))
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})
        except Exception as e:  # noqa: BLE001 - answer with the reason; a dropped connection shows as a bare 502
            sys.stderr.write(f"wam store: start {app} failed: {type(e).__name__}: {e}\n")
            return self._json(500, {"error": f"The App Manager couldn't start {app} ({type(e).__name__})."})

    def _host_access(self, method: str, app: str) -> None:
        """`POST /_host-access/<app>` {"for": "install"|"update"|"allow"}: the owner, on one of their enrolled devices,
        accepts the host access the app asks for. Leaves a one-time grant for exactly the risks listed in the answer;
        the install / update / `wam network allow` that follows uses it. The generic owner gate in _go already ran
        (owner login, not this box, the shell's origin); this adds what an agent cannot be: no bearer, and the
        caller's node is one of the owner's enrolled devices."""
        from . import host_access_gate as gate, owner_devices, store_install as si
        if method != "POST":
            return self._json(405, {"error": "POST only"})
        if self.headers.get("Authorization") is not None:
            return self._json(403, {"error": "host access is accepted by the owner on their own device, not by a bearer caller"})
        if not si.ID.fullmatch(app):
            return self._json(400, {"error": "bad app id"})
        if not gate.enabled(self.cfg.home):
            return self._json(403, {"error": "host-access grants are not turned on on this box", "code": "grants_off"})
        xff = self.headers.get_all("X-Forwarded-For", [])
        hop = xff[0].strip() if len(xff) == 1 else ""      # exactly one value, as the owner edge requires
        why = self.devices().check(hop, self.headers.get("Tailscale-User-Login") or "")
        if why:
            return self._json(403, {"error": "accept host access on your own device in Wizard", "code": why})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size)) if 0 < size <= 1024 else {}
            kind = str((body or {}).get("for") or "")
        except (ValueError, TypeError, AttributeError):
            return self._json(400, {"error": "invalid body"})
        c = self.cfg
        installed = app in installed_ids(c.runtipi())
        kind = kind or ("update" if installed else "install")
        if kind == "install" and not installed:
            where, risks = "any", host_access_risks(c, app, "any")
        elif kind == "update" and installed:
            have = set(host_access_risks(c, app, "installed"))
            where, risks = "store", [r for r in host_access_risks(c, app, "store") if r not in have]
        elif kind == "allow" and installed:
            where, risks = "installed", host_access_risks(c, app, "installed")
        else:
            return self._json(409, {"error": f"cannot {kind} {app} in its current state"})
        if not risks:
            return self._json(409, {"error": f"{app} asks for no host access"})
        return self._json(200, {"app": app, "risks": risks, **gate.issue(c.home, app, risks, kind, recipe_hash(c, app, where))})

    @classmethod
    def devices(cls):
        from . import owner_devices
        return owner_devices.Enrollment(cls.cfg.home)

    @staticmethod
    def _static_asset(method: str, app_id: str) -> bool:
        """The Connections view's own page files (no owner data) load as a frame, so they can't carry the shell
        token; its `api/` calls and every other route still need it when the browser boundary is on."""
        from . import connections_view as cv
        if method != "GET" or not (app_id == cv.PREFIX or app_id.startswith(cv.PREFIX + "/")):
            return False
        sub = app_id.removeprefix(cv.PREFIX).lstrip("/")
        return not sub.startswith("api/") and sub != "api"

    def _connections(self, method: str, path: str, query: dict | None = None) -> None:
        """The Connections view and its owner controls on the shell's origin. The owner gate in _go already ran
        (and, for a POST, check_request: another device, the shell's origin, JSON with X-Wizard-Store)."""
        from . import connections_view as cv, network, store_install as si
        sub = path.lstrip("/").removeprefix(cv.PREFIX)
        if not sub:   # relative asset and API URLs need the trailing slash; Serve strips its mount, so stay relative
            self.send_response(308)
            self.send_header("Location", f"{cv.PREFIX}/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        sub = sub.lstrip("/")
        try:
            if method == "GET":
                if sub == "api/connections":
                    return self._json(200, network.report(self.cfg))
                if sub == "api/apps/wizard/connections":
                    why = si.FROM_BOX if si.from_box(self.headers, si.own_ips()) else None
                    return self._json(200, cv.state(self.cfg.runtipi(), why))
                if sub == "api/agents":
                    return self._json(200, cv.agents(self.cfg.home))
                if sub == "api/connections/restore":
                    return self._json(200, cv.restore_plan(self.cfg, self.cfg.runtipi()))
                got = cv.asset(sub or "index.html", ((query or {}).get("embed") or [""])[0])
                if not got:
                    return self._json(404, {"error": "not found"})
                b, ctype = got
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", cv.CSP)
                self.end_headers()
                self.wfile.write(b)
                return
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= (8192 if sub.startswith("api/agents/") else 1024):
                return self._json(400, {"error": "invalid body size"})
            raw = self.rfile.read(size)
            if sub.startswith("api/agents/"):   # an agent's access: the Agent Service's owner API (agent_access.py)
                return self._json(200, cv.agent_change(self.cfg.home, sub, raw))
            if sub == "api/connections/restore":
                c = self.cfg
                return self._json(200, cv.restore(c, c.runtipi(), raw,
                                                  lambda: (_net_brief(network_step(c, c.runtipi())), write_registry(c))))
            return self._json(200, cv.change(self.cfg.runtipi(), sub, raw))
        except LookupError:
            return self._json(404, {"error": "not found"})
        except (ValueError, PermissionError) as e:
            return self._json(400, {"error": str(e)[:200]})
        except RuntipiError as e:
            return self._json(502, {"error": f"The App Manager couldn't make this change: {str(e)[:240]}"})
        except Exception as e:  # noqa: BLE001 - agent_access.AccessError and friends: say why, never a bare 502
            from . import agent_access
            if isinstance(e, agent_access.AccessError):
                return self._json(e.status, {"error": f"Not changed: {str(e)[:240]}"})
            raise

    def _remove(self, method: str, sub: str) -> None:
        """GET <app>/plan: what removing it does. POST <app> {repo, commit, dependents, empties}: remove exactly that
        reviewed identity. GET <app>: the job. The owner gate in _go already ran (check_request for the POST)."""
        from . import store_remove as sr
        parts = sub.split('/')
        if not parts or not sr.ID.fullmatch(parts[0]) or len(parts) > 2 or (len(parts) == 2 and parts[1] != 'plan'):
            return self._json(404, {'error': 'not found'})
        app_id, is_plan = parts[0], len(parts) == 2
        try:
            if method == 'GET':
                return self._json(200, sr.plan(self.cfg, app_id)) if is_plan else self._json(*sr.status(app_id, self.cfg))
            if is_plan:
                return self._json(404, {'error': 'not found'})
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096:
                return self._json(400, {'error': 'invalid body size'})
            return self._json(*sr.start(self.cfg, app_id, json.loads(self.rfile.read(size))))
        except (ValueError, OSError) as e:
            return self._json(400, {'error': str(e)[:200]})
        except Exception as e:  # noqa: BLE001 - answer with the reason; a dropped connection shows as a bare 502
            sys.stderr.write(f"wam store: remove {app_id} failed: {type(e).__name__}: {e}\n")
            return self._json(500, {'error': f"The App Manager couldn't check this removal ({type(e).__name__}). "
                                             "Nothing was removed."})

    def _github(self, method: str, sub: str) -> None:
        """GET: the sign-in state. POST start / signout with body {}: begin or end it. The owner gate in _go already ran
        (check_request for a POST). Never answers with a token or the device code (github_signin.status())."""
        from . import github_signin as gs
        if sub not in ('', 'start', 'signout'):
            return self._json(404, {'error': 'not found'})
        if (method == 'GET') != (sub == ''):
            return self._json(405, {'error': 'GET _github, or POST _github/start and _github/signout'})
        try:
            if method == 'GET':
                return self._json(200, gs.status())
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 <= size <= 64:
                return self._json(400, {'error': 'invalid body size'})
            if size and json.loads(self.rfile.read(size)) != {}:
                return self._json(400, {'error': 'send {}'})
            return self._json(*(gs.start() if sub == 'start' else (200, gs.signout())))
        except (ValueError, OSError) as e:
            return self._json(400, {'error': str(e)[:200]})
        except Exception as e:  # noqa: BLE001 - answer with the type only: a message could carry request detail
            sys.stderr.write(f"wam store: github sign-in failed: {type(e).__name__}\n")
            return self._json(500, {'error': f"The App Manager couldn't do that ({type(e).__name__})."})

    def _chats_default(self, method: str) -> None:
        from . import chats_views
        try:
            if method == 'POST':
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 256:
                    raise ValueError('invalid body size')
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict) or set(body) != {'default'}:
                    raise ValueError('send {default: installed-provider-id}')
                chats_views.choose(self.cfg.home, body['default'])
                share_registry(self.cfg)
            reg = json.loads((self.cfg.home / 'apps.json').read_text())
            return self._json(200, (reg.get('slots') or {}).get('chats', {'default': chats_views.BUILTIN}))
        except (ValueError, OSError) as e:
            return self._json(400, {'error': str(e)[:200]})

    def _view_revert(self, method: str, app_id: str) -> None:
        """Shell-owned Use original action, behind exactly the Settings/Store owner gate."""
        from . import views
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,40}', app_id):
            return self._json(404, {'error': 'not found'})
        try:
            if method == 'POST':
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 128:
                    raise ValueError('invalid body size')
                if json.loads(self.rfile.read(size)) != {'action': 'revert'}:
                    raise ValueError('send action: revert')
                views.revert(app_id, self.cfg.home)
            view = views.load(app_id, self.cfg.home)
            if not view:
                return self._json(404, {'error': 'not customized'})
            return self._json(200, {'app': app_id, 'active': view['active']})
        except (ValueError, OSError) as e:
            return self._json(400, {'error': str(e)[:200]})

    def _feature_switches(self, method: str) -> None:
        """GET: every feature switch and whether it is on. POST {"id": "<author>/<id>", "on": bool} turns one on or off.
        Reached from the owner's browser at /wizard-os-home/store-install/_feature-switches (the Tracker page runs on
        the shell's origin); _go already checked the owner's Tailscale login and, for POST, Origin + X-Wizard-Store."""
        from . import feature_switches as fs
        try:
            if method == "GET":
                return self._json(200, fs.listing())
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024:
                return self._json(400, {"error": "invalid body size"})
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("expected an object")
            # Origin was checked by _go (the shell's own); an app switch call carries it to the app.
            return self._json(200, fs.set_switch(body.get("id"), body.get("on"), by="owner",
                                                 origin=self.headers.get("Origin")))
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})
        except fs.SwitchError as e:
            return self._json(e.code, {"error": str(e)})

    def _switch_feedback(self, method: str) -> None:
        """POST {"apps": [{"id": "<app>", "switches": [...]}]}: the switch listings the owner's browser read, for the
        anonymous Try new features counts (wam/switch_feedback.py). With the switch off nothing is kept or sent.
        _go already checked the owner's Tailscale login and, for POST, Origin + X-Wizard-Store."""
        from . import switch_feedback as sf
        if method != "POST":
            return self._json(405, {"error": "POST only"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                return self._json(400, {"error": "invalid body size"})
            body = json.loads(self.rfile.read(size))
            if not sf.switch_on():
                return self._json(200, {"on": False, "recorded": []})
            out = sf.record(None, body)
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})
        threading.Thread(target=sf.tick, daemon=True).start()   # send now, not at the next hourly tick
        return self._json(200, {"on": True, **out})

    def _app_updates(self, method: str) -> None:
        """App updates for Settings > About & updates > Apps (wizard-ux#1191; on for everyone, no switch).
        GET: app_updates.owner_status() (mode, holds, failed + reason, last run, due/skipped, notes = one-line
        What's new per app, running = the app updates in progress now, #733). POST {"mode": "auto"|
        "ask"}, {"hold": id}, {"unhold": id}, or {"action": "apply"} with an optional "app": id (Update now / Retry)
        or "apps": [ids], which runs in the background like the nightly timer; while a run is going it is queued for
        that run instead (200 {"started": false, "queued": [ids]}, #764). _go already checked the owner (and Origin for POST)."""
        from . import app_updates as au, store_install as si
        c = self.cfg
        if method == "GET":
            try:
                return self._json(200, au.owner_status(c))
            except Exception as e:  # noqa: BLE001 - Runtipi unreachable: say so, never a stack trace
                return self._json(503, {"error": f"app updates can't be read right now ({type(e).__name__})"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:   # "apps": up to QUEUE_MAX ids (#764)
                return self._json(400, {"error": "invalid body size"})
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("expected an object")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})
        app = body.get("app", body.get("hold", body.get("unhold")))
        if app is not None and not (isinstance(app, str) and si.ID.fullmatch(app)):
            return self._json(400, {"error": "not an app id"})
        if body.get("action") == "apply" and set(body) <= {"action", "app", "apps"}:
            apps = body.get("apps")
            if apps is not None and not (isinstance(apps, list) and 0 < len(apps) <= au.QUEUE_MAX and "app" not in body
                                         and all(isinstance(x, str) and si.ID.fullmatch(x) for x in apps)):
                return self._json(400, {"error": f'"apps" must be a list of 1 to {au.QUEUE_MAX} app ids (or send one "app")'})
            only = [app] if app else list(dict.fromkeys(apps)) if apps else None
            # While a run is going the request waits for it, not refused (#764): the run takes it next. Bare
            # {"action": "apply"} queues every app due now.
            res = au.request_apply(c, only)
            return self._json(200 if res.get("started") or "queued" in res else 409, res)
        if set(body) == {"mode"} and body["mode"] in au.MODES:
            return self._json(200, au.set_mode(body["mode"], c.home))
        if set(body) in ({"hold"}, {"unhold"}):
            return self._json(200, au.hold(app, "hold" in body, c.home))
        return self._json(400, {"error": 'send {"mode": "auto"|"ask"}, {"hold": id}, {"unhold": id} or '
                                         '{"action": "apply"} (optional "app": id or "apps": [ids])'})

    def _app_checks(self, method: str) -> None:
        """Scheduled read-only app checks (wizard-agent-service#1035), passed to the Agent Service with the owner door's
        key. GET ?op=list|actions reads: _go checks only the login on a GET, so the box's own programs are refused here.
        Everything else is POST {"op": ...} after _go's full owner check (another device, the shell's origin)."""
        from . import app_checks, store_install as si
        if method == "GET":
            if si.from_box(self.headers, si.own_ips()):
                return self._json(403, {"error": si.FROM_BOX})
            op = (parse_qs(urlparse(self.path).query).get("op") or ["list"])[0]
            if op not in app_checks.READS:
                return self._json(405, {"error": "POST only"})
            return self._json(*app_checks.forward(self.cfg, json.dumps({"op": op}).encode()))
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 0 < size <= app_checks.MAX_BODY:
            return self._json(400, {"error": "invalid body size"})
        return self._json(*app_checks.forward(self.cfg, self.rfile.read(size)))

    def _external_drive(self, method: str) -> None:
        """Set up a USB drive and copy photos to it (wizard-os#1949). _go checks only the login on a GET, so the box's own
        programs are refused here; a POST passed the full owner check."""
        from . import external_drive as ed, store_install as si
        if method == "GET":
            if si.from_box(self.headers, si.own_ips()):
                return self._json(403, {"error": si.FROM_BOX})
            return self._json(*ed.handle(self.cfg, method, parse_qs(urlparse(self.path).query), None))
        try:
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size)) if 0 < size <= 1024 else None
        except ValueError:
            body = None
        return self._json(*ed.handle(self.cfg, method, {}, body))

    def _backup_health(self, method: str) -> None:
        """Home > Resources > Health rows from this box's own backup (wizard-ux#1743). GET: backup_health.status() ({available, checks: [rows]}). POST
        {"action": "include-main-agent"}: Include it (disk estimate first, then `wam alongside`); 200 either way, with
        ok + message or reason in plain words. _go already checked the owner (and Origin + X-Wizard-Store for POST)."""
        from . import backup_health as bh
        c = self.cfg
        if method == "GET":
            return self._json(200, bh.status(c.home))
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 256:
                return self._json(400, {"error": "invalid body size"})
            body = json.loads(self.rfile.read(size))
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})
        if body != {"action": "include-main-agent"}:
            return self._json(400, {"error": 'send {"action": "include-main-agent"}'})
        return self._json(200, bh.include(c))

    def _updates(self, method: str) -> None:
        """GET: installed vs the channel's release and the owner's mode. POST {"mode": "auto"|"ask"} saves the choice;
        POST {"channel": "stable"|"latest"} saves the channel;
        POST {"action": "apply"} starts the update (the installer's detached rerun). Never forced from a browser:
        an unpinned box refuses. POST {"action": "check"} (Check for updates, wizard-os#1111) reads the channel's
        release again now instead of the ~10 minute cache and answers the status plus `checked_at`."""
        from . import updates
        if method == "GET":
            st = updates.status()
            if (st.get("hermes") or {}).get("behind"):   # wizard-os#1485: one Notifications entry
                from . import hermes_behind
                threading.Thread(target=hermes_behind.after_read, args=(None, st["hermes"]), daemon=True).start()
            return self._json(200, st)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024:
                return self._json(400, {"error": "invalid body size"})
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("expected an object")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": str(e)[:200]})
        if body == {"action": "check"}:
            return self._json(200, updates.check())
        if body == {"action": "hermes_update"}:
            # Hermes behind the release pin (wizard-os#1485): move it to exactly the pin through the existing
            # explicit path, started detached.
            from . import hermes_behind
            res = hermes_behind.start()
            return self._json(200 if res.get("started") or not res.get("error") else 409, res)
        if body.get("action") == "apply" and set(body) <= {"action", "anyway", "when_idle"} and \
                all(isinstance(body.get(k, False), bool) for k in ("anyway", "when_idle")):
            # A Mac's VM: the Mac copies the disk first, then starts it (updates.request_host_apply).
            # While Wizard is working on something the update would stop, the answer is `waiting` + `waiting_for`;
            # the owner then sends anyway (Update anyway) or when_idle (Update when they finish).
            kw = {"anyway": body.get("anyway", False), "when_idle": body.get("when_idle", False)}
            res = updates.request_host_apply(**kw) if updates.by_host() else updates.apply(**kw)
            if (res.get("started") or res.get("requested")) and updates.mode() == "ask":
                updates.answer("apply")   # Install now uses up today's Ask me prompt too (wizard-os#1672)
            return self._json(200 if res.get("started") or not res.get("error") else 409, res)
        if body.get("action") in ("when_idle_cancel", "when_idle_quiet") and set(body) == {"action"}:
            # Asked again after 6 hours of waiting: Cancel (the update stays ready in Settings) or Stop reminding me.
            return self._json(200, updates.when_idle_answer(None, body["action"].rsplit("_", 1)[1]))
        if body.get("action") == "postpone" and set(body) == {"action"} and updates.by_host():
            # Not tonight, the answer to a Mac's 5-minute heads-up before an Automatic update.
            res = updates.postpone_host()
            return self._json(200 if res.get("started") or not res.get("error") else 409, res)
        if set(body) == {"mode"} and body["mode"] in updates.MODES:
            return self._json(200, {**updates.set_mode(body["mode"]), **updates.status()})
        if body.get("action") in ("tonight", "skip", "later") and set(body) <= {"action", "version"} and \
                isinstance(body.get("version", ""), str):
            # Ask me's prompt (wizard-os#1672): Tonight installs the newest release overnight; Skip skips `version`
            # (the next release asks again); `later` is Skip from older shells.
            return self._json(200, {**updates.answer(body["action"], version=body.get("version")), **updates.status()})
        if set(body) == {"timezone"} and isinstance(body["timezone"], str):
            # A device's own timezone, for the overnight window while the owner has none in settings.json.
            try:
                return self._json(200, updates.set_timezone(body["timezone"]))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        if set(body) == {"channel"} and body["channel"] in updates.CHANNELS:
            return self._json(200, {**updates.set_channel(body["channel"]), **updates.status()})
        return self._json(400, {"error": 'send {"mode": "auto"|"ask"|"off"}, {"channel": "stable"|"latest"}, '
                                         '{"action": "apply"[, "anyway": true | "when_idle": true]}, {"action": "check"}, '
                                         '{"action": "hermes_update"}, {"action": "tonight"|"skip"[, "version": v]}, '
                                         '{"timezone": "<zone>"} or {"action": "when_idle_cancel"|"when_idle_quiet"}'})

    def do_GET(self):  # noqa: N802
        self._go("GET")

    def do_POST(self):  # noqa: N802
        self._go("POST")


class GatewayStoreHandler(StoreHandler):
    """Store Get and the allowlisted Settings/Tracker routes for the private gateway on loopback :7792
    (store_install.py: gateway listener). Everything else (remove, host access, views) stays on :7791."""
    gateway = True


UPDATES_PATH = "_updates"
APP_UPDATES_PATH = "_app-updates"
BACKUP_HEALTH_PATH = "_backup-health"
APP_CHECKS_PATH = "_app-checks"
EXTERNAL_DRIVE_PATH = "_external-drive"
FEATURE_SWITCHES_PATH = "_feature-switches"
WITHDRAWN_SWITCHES_PATH = "_withdrawn-switches"
SWITCH_FEEDBACK_PATH = "_switch-feedback"
MAIN_COMPARE_PATH = "_main-compare"
DISK_PATH = "_disk"


# ---------------------------------------------------------------- main

def _sets(pairs: list[str]) -> dict[str, str]:
    out = {}
    for p in pairs or []:
        k, sep, v = p.partition("=")
        if not sep:
            raise SystemExit(f"--set expects KEY=VALUE, got {p!r}")
        out[k] = v
    return out


# Everything runtipi-cli does, wam does too: these commands go straight to runtipi-cli, unchanged.
RUNTIPI_COMMANDS = {"app", "appstore", "installed", "start", "stop", "restart", "prepare", "debug",
                    "reset-password", "update", "version", "completion"}


def _short_ids(runtipi_root: Path, args: list[str]) -> list[str]:
    """`wam app update hermes-frontend-3` -> `... hermes-frontend-3:wizardapps` when exactly one store has it."""
    if not args or args[0] != "app":
        return args
    out = list(args)
    for i, tok in enumerate(out[2:], start=2):
        if tok.startswith("-") or ":" in tok:
            continue
        hits = sorted(p.parent.name for p in (runtipi_root / "apps").glob(f"*/{tok}") if p.is_dir())
        if len(hits) == 1:
            out[i] = f"{tok}:{hits[0]}"
    return out


# Runtipi gives install/update max(QUEUE_TIMEOUT_IN_MINUTES, 30) minutes, then waits one more such period for a
# command that has not started, and for one it is running until it ends (queue/lifecycle-timeouts.ts,
# queue.entity.ts, #721). Wait a little longer than both; past that the app still reports `updating` and is never
# started on top of the running update (#711).
LONG_COMMAND_MINUTES = 30


def update_wait_s(c: "Config") -> int:
    try:
        minutes = int(read_env(Path(c.runtipi_root) / ".env").get("QUEUE_TIMEOUT_IN_MINUTES") or 5)
    except (OSError, ValueError, TypeError):
        minutes = 5
    return 2 * max(minutes, LONG_COMMAND_MINUTES) * 60 + 100


JOB_ENDED = {"succeeded", "failed", "cancelled"}
DOWNLOAD_RETRY_DELAY = 30   # wizard-messenger#509: wait this long before asking Runtipi again after a dropped download
# A job message that is about getting images (Runtipi 4.12 pulls the new version's images first, before any backup or
# stop) and ends in a network error: the box's connection dropped, the app's release is fine. A bare "connection
# refused" is left out on purpose: it is also what a Runtipi queue that can't be reached says (#53), which a retry
# won't fix. #2018: Docker's own `dial tcp <address>` (any reason, but never the queue's port) is a registry nobody
# reached, and so is one answered by something else (a Wi-Fi sign-in page, a local web server): a wrong certificate,
# plain http, or a connection closed at once (`"https://...": EOF`). A registry that does answer about the image
# ("denied", "manifest unknown") is the release's problem and never matches; "too many requests" is about the box.
# wizard-tinfoil#53: the Runtipi fork (curator-mirrors.ts SOURCE_DOWNLOAD_FAILED) could not download the new version's
# source from GitHub nor from the WizardOS mirror; like a dropped image pull, nothing changed on the box.
_SOURCE_DROP = re.compile(r"the new version's source could not be downloaded", re.I)
_PULL_WORDS = re.compile(r"\b(pull(ing|ed)?|download(ing|ed)?|failed to copy|failed to resolve reference|manifests?|layers?|registry)\b", re.I)
_NET_DROPS = re.compile(
    r"connection timed out|i/o timeout|tls handshake timeout|connection reset by peer|unexpected eof|no such host|"
    r"network is unreachable|temporary failure in name resolution|server misbehaving|client\.timeout exceeded|"
    r"context deadline exceeded|timeout awaiting response headers|net/http: request canceled|"
    r"http2: (server sent goaway|client connection lost)|"
    r"\bdial tcp\b(?! \S*:5672\b)|\": eof\b|\btls: |\bx509: |server gave http response to https client|"
    r"\btoomanyrequests\b|\b429 too many requests\b|"
    r"\b(502 bad gateway|503 service unavailable|504 gateway time-?out)\b", re.I)


def download_dropped(message) -> bool:
    """Whether a failed Runtipi job message says the new images could not be downloaded because the connection dropped
    (wizard-messenger#509: `failed to copy: read tcp ...:443: read: connection timed out` mid-pull). Such an update
    changed nothing and is worth trying again soon; it says nothing about the app's new version. Never when Runtipi
    also says its recovery failed (it could not put the previous files back): that app needs a look, not a retry."""
    text = str(message or "")
    if re.search(r"recovery failed", text, re.I):
        return False
    return bool(_SOURCE_DROP.search(text) or (_PULL_WORDS.search(text) and _NET_DROPS.search(text)))


def job_reason(message, limit: int = 300) -> str:
    """One line of a Runtipi job message, at most `limit` characters. A long message keeps its start and its END:
    a failed `compose up` prints its progress lines first and Docker's actual error last, and keeping only the start
    hid the cause in update reports (wizard-messenger#395: "... messenger-1 Recreate" and nothing after it)."""
    text = " ".join(str(message or "no reason given").split())
    if len(text) <= limit:
        return text
    head = limit // 3
    return f"{text[:head].rstrip()} … {text[-(limit - head - 3):].lstrip()}"


def update_job(rt, urn: str, request, timeout: float, *, sleep=time.sleep, clock=time.monotonic) -> dict | None:
    """Follow Runtipi's update job (Runtipi 4.12 AppJobService) to its end and return it.

    #971: an update job can wait for one of Runtipi's three job slots while the app still shows its old status, and a
    job that fails (e.g. its backup could not copy the app data) puts the old files back and the old status. Read by
    status alone, "not started yet", "done" and "rolled back" all look like `running`, and the reason was lost.

    None only when the job can't be followed at all: no request id, a Runtipi without the job route (it answers 404:
    pre-4.12, which runs updates through its queue), or a job Runtipi no longer knows (it restarted, or a newer job
    replaced it). The caller then reads the app's status as before. A job still active at `timeout`, or a Runtipi that
    stopped answering, comes back as the last job seen (`status` not ended), never as None (Codex P1s)."""
    rid = request.get("requestId") if isinstance(request, dict) else None
    if not isinstance(rid, str) or not rid:
        return None
    path = f"/app-lifecycle/{urn}/job?requestId={quote(rid, safe='')}"
    deadline = clock() + timeout
    seen = None
    while True:
        try:
            job = (rt.req("GET", path) or {}).get("job")
            if not isinstance(job, dict):
                return None   # Runtipi no longer knows this job
            seen = job
            if job.get("status") in JOB_ENDED:
                return job
        except RuntipiError as e:
            if seen is None and " -> 404:" in str(e):
                return None   # no job route on this Runtipi
        except (OSError, ValueError, AttributeError):
            pass              # a busy Runtipi missed one answer: ask again
        if clock() >= deadline:
            return seen or {"status": "unknown", "phase": "unknown",
                            "message": "Runtipi did not answer about its update job"}
        sleep(2)


def request_update(rt, urn: str, send, from_version, timeout: float, *, sleep=None, clock=None) -> dict:
    """`send()` (rt.update), but a Runtipi that is busy with another operation on this app (409 "already has an active
    job", #1218, or "Wait for the current app operation to finish.", #1418) is not a failed update: wait for that job
    (or, with no job to follow, the app's status) to end (within `timeout`), then
      - that job was an update that already moved the app off `from_version`: follow it as this update (its
        requestId comes back, so update_job reads its end; nothing is asked twice). An operation with no job
        (a restore runs through Runtipi's queue) is never taken for an update, even when it changed the version;
      - otherwise: ask once more.
    Still busy after that: RuntipiBusy. Nothing was changed by this update then, so callers report it as busy,
    never as a failure, never roll back."""
    try:
        return send()
    except RuntipiBusy as e:
        first = e
    print(f"{urn}: Runtipi is busy with another job on it; waiting for that job to end", file=sys.stderr, flush=True)
    try:
        job = (rt.req("GET", f"/app-lifecycle/{urn}/job") or {}).get("job")
    except (RuntipiError, OSError, ValueError, AttributeError):
        job = None
    rid = job.get("requestId") if isinstance(job, dict) else None
    if isinstance(rid, str) and rid and job.get("status") not in JOB_ENDED:
        job = update_job(rt, urn, {"requestId": rid}, timeout, sleep=sleep or time.sleep,
                         clock=clock or time.monotonic)
        if job is not None and job.get("status") not in JOB_ENDED:
            raise RuntipiBusy(f"Runtipi was still busy with another {job.get('command') or ''} job on {urn} after "
                              f"{max(1, round(timeout / 60))} min ({job.get('status')}, {job.get('phase')})".replace("  ", " "))
    else:   # no job to follow (or Runtipi forgot it, or it ended while the app's status still says busy, #1418):
        # wait for the app itself to settle
        try:
            rt.wait_status(urn, {"running", "stopped", "update_error", "missing"}, timeout)
        except Exception:  # noqa: BLE001 - asking again below says what Runtipi thinks
            pass
    if isinstance(job, dict) and job.get("command") == "update" and job.get("status") == "succeeded" and rid:
        try:
            now = ((rt.app(urn) or {}).get("app") or {}).get("version")
        except (RuntipiError, OSError, ValueError, AttributeError):
            now = None
        if now is not None and str(now) != str(from_version):
            print(f"{urn}: the other job was an update and it finished; using its result", file=sys.stderr, flush=True)
            return {"requestId": rid, "followed": True}
    try:
        return send()
    except RuntipiBusy as e:
        raise RuntipiBusy(f"{e} (still busy after waiting for the job before it; first: {first})"[:600]) from None


def rename_instead_of_update(c: "Config", app_id: str) -> dict | None:
    """`wam app update <old>` for an app its publisher renamed (wizard.md renamed_from, #832): move it to its new id
    (data, settings, connections; the old app is retired) instead of updating it in place, and finish a move an
    earlier run left half done. None: no rename is due, update as usual. System apps move only with WizardOS."""
    from . import app_rename, app_updates
    app, _, store = app_id.partition(":")
    if (store and store != STORE) or app in app_updates.SYSTEM_APPS:
        return None
    try:
        rows = [d for d in app_rename.due(c, only=[app]) if d["from"] == app]
    except Exception as e:  # noqa: BLE001 - a rename check never blocks the update
        print(f"note: app rename not checked ({str(e)[:120]})", file=sys.stderr)
        return None
    if not rows:
        return None
    d = rows[0]
    print(f"{app} is now {d['to']}: moving it to its new id", file=sys.stderr, flush=True)
    extra = {"repo": d["repo"], "staging": True} if d.get("staging") else {}
    return app_rename.migrate(c, app, d["to"], **extra)


def _older_update(c: "Config", app_id: str) -> tuple[str, str] | None:
    """(target, installed) version names when updating `app_id` would install a lower version (#914)."""
    from . import app_updates
    try:
        return app_updates.older(c.runtipi_root, STORE, app_id.split(":", 1)[0])
    except Exception:  # noqa: BLE001 - unreadable recipes: the update itself decides
        return None


def _older_updates(c: "Config", targets: list[str]) -> dict:
    """{target: (target version, installed version)} for each named Wizard-store app (every one when none is named:
    the bulk form) whose update would install a lower version (#914)."""
    if not targets:
        try:
            targets = sorted(p.name for p in (Path(c.runtipi_root) / "apps" / STORE).iterdir() if p.is_dir())
        except OSError:
            targets = []
    return {t: low for t in targets if (":" not in t or t.split(":", 1)[1] == STORE) and (low := _older_update(c, t))}


def app_update(c: "Config", app_id: str, backup: bool = True, timeout: int | None = None, allow_host_access: bool = False,
               settings=None, promotion: str | None = None) -> dict:
    """See _app_update. An update of the Agent Service first waits for its
    running chats (the restart gate), then must pass its health check, else the backup it just made is restored."""
    from . import graceful_restart
    urn = app_id if ":" in app_id else f"{app_id}:{STORE}"
    more = {"promotion": promotion} if promotion else {}
    if not graceful_restart.applies(urn, getattr(c, "home", None), STORE):
        return _app_update(c, app_id, backup, timeout, allow_host_access, settings, **more)
    return graceful_restart.update(c, urn, lambda: _app_update(c, app_id, backup, timeout, allow_host_access,
                                                                settings, **more), backup=backup)


def _app_update(c: "Config", app_id: str, backup: bool = True, timeout: int | None = None, allow_host_access: bool = False,
                settings=None, promotion: str | None = None) -> dict:
    """Update one app through the App Manager API (the queued, rolled-back path the web UI uses), not runtipi-cli,
    whose direct queue call can fail and leave the app stopped. A running app is running again afterwards.

    `settings(rt, urn) -> missing`: fills the saved settings the new version newly requires (app_updates /
    release_updates). It runs only once the update is admitted (installed, owner gate for new host access passed),
    so a refused update never changes saved settings; when it returns what only the owner can give, nothing
    changes and the update stops (SystemExit, first line \"the new version needs ...\")."""
    if app_id.split(':', 1)[0] == 'hermes-agent':
        from .hermes_promotion import authorize   # `promotion`: an approved one release_updates hands over (#1185)
        try:
            authorize(promotion)
        except (ValueError, OSError) as exc:
            raise SystemExit(str(exc)) from None
    rt = c.runtipi()
    urn = app_id if ":" in app_id else f"{app_id}:{STORE}"
    if urn.endswith(f":{STORE}"):   # #1839: its data first, or the updated app starts on files it can't use
        finish_alongside_off(c, rt, only={urn.split(":", 1)[0]})
    before = ((rt.app(urn) or {}).get("app") or {})
    if not before:
        raise SystemExit(f"{app_id} is not installed")
    was_running = before.get("status") == "running"
    # #1063: half running (a container crash-looping) is recorded `stopped`, yet it was running: start it afterwards
    partly = not was_running and partly_running(urn, before.get("status"))
    from . import update_strand
    # #730: an app an earlier update left stopped (#711) was running before it: this update brings it back
    revive = not was_running and not partly and update_strand.stranded(c, urn, before.get("status"))
    was_running = was_running or revive or partly
    app, store = urn.split(":", 1)
    if store == STORE and app in alongside.PIN_VARS and alongside.load(c.home):
        # Runtipi merges user-config after the recipe: a stale alongside image wins unless refreshed BEFORE update.
        role = {alongside.LEGACY_BUNDLE: "bundle", "wizard-ux": "shell", "wizard-agent-service": "service"}[app]
        alongside.write_shell_override(c.runtipi_root, store, app, c.home, role)
        if role != "shell":
            _session_timer_on_update(c)
    if store == STORE:   # #1665: the release's image on a stock box (an installer run moves it, others keep it)
        from . import release_image
        release_image.sync_app(c.home, c.runtipi_root, store, app)
    if store == STORE:
        # Same owner gate as install: an update must not bring in host access (or networks the app does not own)
        # that the installed recipe didn't have, unless the owner allowed this app.
        from . import network as _network
        from . import host_access_gate as _gate
        new = [r for r in host_access_risks(c, app, "store") if r not in set(host_access_risks(c, app, "installed"))]
        gated = _gate.enabled(c.home)
        rh = recipe_hash(c, app, "store") if new and gated else ""
        if not gated and new and not allow_host_access and app not in _network.host_access_allowed(c.home):
            raise SystemExit(f"REFUSED: the update of {app} asks for access that escapes app isolation:\n  - " +
                             "\n  - ".join(new) + f"\nNothing changed. Update it only if you trust it completely:\n"
                             f"  wam app update {app} --allow-host-access")
        if gated and new and not _gate.valid(c.home, app, new, "update", rh):
            raise SystemExit(_gate.refusal(app, new, "update") + "\nNothing changed.")
        if settings is not None:   # admitted: only now may new required settings be written (#582)
            missing = settings(rt, urn)
            if missing:
                raise SystemExit("the new version needs " + "; ".join(missing) +
                                 f"\nNothing changed: {app} keeps its current version.")
        if new:
            label = "owner allowed" if gated else "owner flag"
            print(f"WARNING: {app} is updated WITH HOST ACCESS ({label}): " + "; ".join(new), file=sys.stderr)
            if gated and not _gate.consume(c.home, app, new, "update", rh):
                raise SystemExit(_gate.refusal(app, new, "update") + "\nNothing changed.")
            _network.set_host_access_allowed(c.home, app, True)
        # the override must match the recipe the update applies (a renamed/removed service would make Compose refuse it)
        pre = network_step(c, rt, restart=False, fresh={app})
        if _network.enabled(c.home) and (pre or {}).get("errors"):
            network_step(c, rt, restart=False)   # back to the override for the installed recipe
            raise SystemExit(f"{app} not updated: its isolated networks could not be prepared for the new version "
                             f"({'; '.join(pre['errors'])[:300]}). Fix that and retry (`wam network reconcile`), or "
                             f"turn isolation off with `wam network off`")
    if store == STORE:
        try:
            if backfill_owner_login(c, app):
                print(f"note: {app} now answers only the box owner's tailnet login", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - never fail the update for it
            print(f"note: owner login not written for {app} ({str(e)[:120]})", file=sys.stderr)
        try:   # #708: the regenerated env must keep the hosts the app trusts, or it answers "Unknown host"
            keep_trusted_hosts(c, app)
        except Exception as e:  # noqa: BLE001 - never fail the update for it
            print(f"note: trusted hosts not kept for {app} ({str(e)[:120]})", file=sys.stderr)
        from . import inbox_tokens   # #804: a recipe that starts asking for its inbox token gets it now
        inbox_tokens.before_start(c, app, prefer="store")
        if alongside.load(c.home):   # #1645: a version that starts mounting the Claude login gets the live one
            link_claude_login(c, app, (registry_apps(c).get(app) or {}).get("provides") or [], store_first=True)
        try:   # #1921: an update is also how an owner or agent reconnects an app that can't reach the agent
            connect_dashboard(c, rt, app)
        except Exception as e:  # noqa: BLE001 - never fail the update for it
            print(f"note: {app}'s agent address was not checked ({str(e)[:160]})", file=sys.stderr)
    started_ms = int(time.time() * 1000)
    if timeout is None:
        timeout = update_wait_s(c)
    from . import live_sockets
    attempts = 0
    try:
        with live_sockets.aside(c, rt, urn, backup) as sockets:
            while True:
                attempts += 1
                # #1218: Runtipi busy with another job on the app (409) waits for that job instead of failing
                request = request_update(rt, urn, lambda: rt.update(urn, perform_backup=backup,
                                                                    **({"promotion": promotion} if promotion else {})),
                                         before.get("version"), timeout)
                time.sleep(3)
                job = update_job(rt, urn, request, timeout)   # #971: the job's own end and reason, if it has jobs
                if job is not None and job.get("status") not in JOB_ENDED:   # busy past the wait: never wait twice
                    status = ((rt.app(urn) or {}).get("app") or {}).get("status") or "missing"
                else:
                    status = rt.wait_status(urn, {"running", "stopped", "update_error", "missing"}, timeout)
                # wizard-messenger#509: the images' download dropped (Runtipi pulls before it backs up or stops
                # anything, and kept the installed version): ask once more, the pull resumes from the layers it already has. Only
                # when the app is back exactly as it was (a failed recovery leaves it `stopped`: Codex P2).
                if attempts == 1 and job and job.get("status") == "failed" and status == before.get("status") \
                        and status in ("running", "stopped") and download_dropped(job.get("message")):
                    print(f"{app_id}: downloading the new version dropped ({job_reason(job.get('message'), 160)}); "
                          f"trying once more in {DOWNLOAD_RETRY_DELAY} s", file=sys.stderr, flush=True)
                    time.sleep(DOWNLOAD_RETRY_DELAY)
                    continue
                # #2057: something came or went in the data while Runtipi copied it: once more, its sockets aside sooner
                if attempts == 1 and sockets and job and job.get("status") == "failed" \
                        and status == before.get("status") and live_sockets.copy_failed(job.get("message")):
                    print(f"{app_id}: Runtipi could not copy its data before the update; trying once more",
                          file=sys.stderr, flush=True)
                    sockets.early = True
                    continue
                break
    except BaseException as e:
        # #730: if this left it stopped, the next update or recover starts it again. Busy (#1218): Runtipi took no
        # update from us, so nothing was left stopped by it.
        if was_running and not isinstance(e, RuntipiBusy):
            update_strand.mark(getattr(c, "home", None), urn, f"{type(e).__name__}: {e}")
        if store == STORE:   # the update was never queued (or we lost track of it): back to the installed topology
            network_step(c, rt, restart=False)
        raise
    after = ((rt.app(urn) or {}).get("app") or {})
    restarted = False
    if was_running and status not in ("running", "updating"):
        # never while Runtipi still reports `updating`: the start would queue behind the update and time out (#711)
        rt.start(urn)
        status = rt.wait_status(urn, {"running"}, 300)
        restarted = True
    out = {"id": app_id, "urn": urn, "status": status, "version": after.get("version"),
           "from_version": before.get("version"), "restarted": restarted}
    if revive:
        out["revived"] = True   # it was left stopped by a failed update, so it is started again (#730)
    if partly:
        out["partly_running"] = True   # #1063: it ran with some containers down before; started again
    if not was_running and status == "stopped":
        out["left_stopped"] = True   # #1063: the owner had it stopped; the update keeps it that way
    if status != "running" and was_running:
        out["error"] = "the app did not come back; see `docker logs runtipi`"
        update_strand.mark(getattr(c, "home", None), urn, f"update ended {status}")
    elif status == "running":
        update_strand.clear(getattr(c, "home", None), urn)
    if job and job.get("status") != "succeeded":
        # #971: Runtipi put the previous version back (or is still busy with it); say so instead of reporting an update
        why = job_reason(job.get("message"))
        out["job"] = {"status": job.get("status"), "phase": job.get("phase"), "message": why}
        if job.get("status") in ("failed", "cancelled"):
            kept = "; the installed version was kept" if status in ("running", "stopped") else ""
            problem = f"Runtipi did not update {app_id}: {why}{kept}"
            if kept and status == before.get("status") and download_dropped(job.get("message")):
                out["download_dropped"] = True   # wizard-messenger#509: the box's connection, not the app's release
                times = " twice" if attempts > 1 else ""
                problem = f"Runtipi did not update {app_id}: downloading the new version dropped{times} ({why}){kept}"
        else:
            problem = (f"Runtipi's update of {app_id} did not finish in {timeout // 60} min (job {job.get('status')}, "
                       f"{job.get('phase')}); `wam app update {app_id}` again once it has")
        out["error"] = problem + (f"; {out['error']}" if out.get("error") else "")
    if store == STORE:   # the update may change what it declares (uses:) or its services
        out["networks"] = _net_brief(network_step(c, rt))
    if backup and status in ("running", "stopped") and not out.get("error"):
        # Bounded retention: keep the copy this update just made, remove this app's older ones past the minimum age.
        # Only through Runtipi's backup API, only for this urn, and never a reason to fail the update.
        pruned = update_backups.prune_app(rt, urn, started_ms, getattr(c, "update_backups", None),
                                          home=getattr(c, "home", None))
        if pruned["deleted"]:
            out["backups_pruned"] = pruned["deleted"]
        if pruned["errors"]:
            out["backup_prune_warning"] = "; ".join(pruned["errors"])[:300]
            print(f"WARNING: {app_id} updated, but its old backups were not all removed: "
                  f"{out['backup_prune_warning']}", file=sys.stderr)
    if store == STORE and status == "running" and not out.get("error"):
        sealed = boundary_after_app(c, app, "updated")   # WAM#1043
        if sealed:
            out["browser_boundary"] = sealed
    return out


def _session_timer_on_update(c) -> None:
    """wizard-messenger#352: a box switched to alongside mode before the remount timer existed (#577) never got it, so
    a stale state.db-wal/-shm mount needed a hand-made restart script. Every update of the side that reads Hermes's
    state.db (the Agent Service or the old bundle) puts the timer in place, or takes it away when session files are not
    shared, the same rule `wam alongside` uses. Never fails the update."""
    try:
        st = alongside.load(c.home)
        if not st:
            return
        out = session_mounts_timer(c, st)
    except Exception as e:  # noqa: BLE001 - never fail the update for it
        out = f"error: {str(e)[:160]}"
    if out.startswith("error"):
        print(f"note: {session_mounts.UNIT}.timer not set up ({out[:160]})", file=sys.stderr)


def _backfill_owner_logins(runtipi_root: Path, targets: list[str]) -> None:
    """backfill_owner_login for each named store app, or every installed store app when none is named (--all)."""
    from types import SimpleNamespace
    c = SimpleNamespace(runtipi_root=runtipi_root, home=registry.home())
    if targets:
        ids = [t.split(":", 1)[0] for t in targets if ":" not in t or t.split(":", 1)[1] == STORE]
    else:
        root = runtipi_root / "apps" / STORE
        ids = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    for app in ids:
        try:
            if backfill_owner_login(c, app):
                print(f"note: {app} now answers only the box owner's tailnet login", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - never fail the update for it
            print(f"note: owner login not written for {app} ({str(e)[:120]})", file=sys.stderr)
        try:   # #708: the bulk/flag-first update regenerates the env too
            keep_trusted_hosts(c, app)
        except Exception as e:  # noqa: BLE001 - never fail the update for it
            print(f"note: trusted hosts not kept for {app} ({str(e)[:120]})", file=sys.stderr)
        from . import inbox_tokens   # #804
        inbox_tokens.before_start(c, app, prefer="store")
        if alongside.load(c.home):   # #1645, as app_update
            link_claude_login(c, app, (registry_apps(c).get(app) or {}).get("provides") or [], store_first=True)
    if any(app in (alongside.LEGACY_BUNDLE, "wizard-agent-service") for app in ids):
        _session_timer_on_update(c)   # wizard-messenger#352: the flag-first/bulk forms skip app_update()


def _graceful_passthrough(argv: list[str]) -> int | None:
    """runtipi-cli must not restart the Agent Service behind the gate's back:
    a flag-first update/restart of it (`wam app update --no-backup wizard-agent-service`) goes through app_update /
    app_lifecycle like the plain form, and a bulk form (`--all`, no target) is refused with the commands to use.
    None: not concerned, hand it to runtipi-cli as before."""
    if argv[:1] != ["app"] or len(argv) < 2 or argv[1] not in ("update", "restart"):
        return None
    from . import graceful_restart
    targets = [a for a in argv[2:] if not a.startswith("-")]
    if targets and not any(t.split(":", 1)[0] == graceful_restart.APP for t in targets):
        return None
    c = Config()
    if not targets or len(targets) > 1:
        print("the Agent Service waits for its running chats before a restart (#642), so "
              f"it is not part of a bulk `wam app {argv[1]}`: run `wam app {argv[1]} {graceful_restart.APP}` on its own, "
              "and name the other apps one by one", file=sys.stderr)
        return 1
    if argv[1] == "restart":
        res = app_lifecycle(c, "restart", targets[0])
    else:
        from . import app_updates   # #1655: fill settings the new version newly requires, like the hourly run
        res = app_update(c, targets[0], backup="--no-backup" not in argv, allow_host_access="--allow-host-access" in argv,
                         settings=app_updates.settings_step(c, targets[0]))
    print(json.dumps(res, indent=2))
    return 1 if res.get("error") else 0


def runtipi_cli(runtipi_root: Path, args: list[str]) -> int:
    if args[:2] == ['app', 'update']:
        targets = [arg for arg in args[2:] if not arg.startswith('-')]
        if not targets or any(arg.split(':', 1)[0] == 'hermes-agent' for arg in targets):
            from .hermes_lock import authorize
            authorize()  # flag-first and bulk passthrough must not bypass the pause
        # The flag-first and bulk forms (`--no-backup <id>`, `--all`) skip app_update(); they still need the owner
        # login a recipe started declaring, or Files/Tinfoil keep admitting any tailnet login.
        _backfill_owner_logins(runtipi_root, targets)
    exe = runtipi_root / "runtipi-cli"
    if not exe.is_file():
        print(f"error: {exe} not found (set RUNTIPI_ROOT)", file=sys.stderr)
        return 1
    return subprocess.call([str(exe), *_short_ids(runtipi_root, args)], cwd=runtipi_root)


def main(argv: list[str] | None = None) -> int:
    if argv is None:  # a real command line (python -m wam or the console script), never a programmatic call
        # A Builder-bundle copy of wam hands every box command to the box's own (current) wam (bundle_delegate.py).
        from .bundle_delegate import delegate
        if delegate(sys.argv[1:]):
            return 0   # a downgrade the bundle refused and reported (exec never returns)
        from .bundle_delegate import container_stop
        if container_stop(sys.argv[1:]):
            return 1   # a box command in the agent's container: said so in one line, nothing ran
        from .docker_group import reexec_with_docker_group, use_owner_docker
        use_owner_docker()
        reexec_with_docker_group()
    argv = sys.argv[1:] if argv is None else argv
    # Builder lives in its own module; lifecycle/global registry remains separate.
    if argv and argv[0] == "grants":
        gp = argparse.ArgumentParser(prog="wam grants")
        gs = gp.add_subparsers(dest="action", required=True)
        gs.add_parser("list")
        gs.add_parser("pending")      # connections waiting for the owner (their provider is sensitive) + recent notices
        proposed = gs.add_parser("proposed"); proposed.add_argument("app")
        # grant = Reconnect / Approve, revoke = Disconnect / Deny (sticky: updates and app requests never re-add it)
        for action in ("grant", "revoke", "approve", "deny"):
            p = gs.add_parser(action); p.add_argument("app"); p.add_argument("to")
        sens = gs.add_parser("sensitive"); sens.add_argument("app"); sens.add_argument("on", choices=("on", "off"))
        # Restore defaults: app-to-app links back to what the apps declare (the owner's cuts and own links dropped)
        rs = gs.add_parser("reset", help="Restore defaults: show what changes, then apply with --yes")
        rs.add_argument("--yes", action="store_true", help="apply without asking")
        ga = gp.parse_args(argv[1:])
        if any(not re.fullmatch(r"(?:slot:)?[a-z0-9][a-z0-9-]{1,40}", value) for value in (getattr(ga, "app", "valid"), getattr(ga, "to", "valid"))):
            gp.error("invalid app or slot id")
        c = Config(); rt = c.runtipi()
        if ga.action == "reset":
            from . import connections_reset, network as nw
            changes = connections_reset.plan(nw.connection_state(c, rt), nw.report(c, rt))
            print("Restore defaults: app-to-app links go back to what the apps are designed to have.")
            print("\n".join(f"  - {x['text']}" for x in changes) if changes else "  Nothing to change: the links are the defaults.")
            if not changes:
                return 0
            if not ga.yes:
                if not sys.stdin.isatty() or input("Restore defaults? [y/N] ").strip().lower() not in ("y", "yes"):
                    print("Not changed.")
                    return 1
            out = connections_reset.apply(c, rt, lambda: _net_brief(network_step(c, rt)),
                                          expect=connections_reset.plan_id(changes))
            write_registry(c)
            print(json.dumps({"restored": len(out["changed"]), "mode": (out.get("state") or {}).get("mode")}, indent=2))
            return 0
        if ga.action == "list": result = rt.req("GET", "/apps/wizard/grants")
        elif ga.action == "pending":
            st = rt.req("GET", "/apps/wizard/connections")
            result = {"pending": st.get("pending", []), "sensitive": st.get("sensitive", []),
                      "notices": list(reversed(st.get("notices", [])))[:10]} if isinstance(st, dict) else st
        elif ga.action == "proposed": result = rt.req("GET", f"/apps/{ga.app}:wizardapps/proposed-grants")
        elif ga.action == "sensitive":
            result = rt.req("POST", f"/apps/{ga.app}:wizardapps/sensitive", {"sensitive": ga.on == "on"})
            net_res = _net_brief(network_step(c, rt))   # turning it off approves what was waiting: links now
            if isinstance(result, dict) and net_res:
                result = {**result, "networks": net_res}
            write_registry(c)
        else:
            result = rt.req("POST", f"/apps/{ga.app}:wizardapps/app-grants", {"to": ga.to, "approve": ga.action in ("grant", "approve")})
            # a grant is a declared connection: its link appears (or, revoked, disappears) now, live
            net_res = _net_brief(network_step(c, rt))
            if isinstance(result, dict) and net_res:
                result = {**result, "networks": net_res}
            write_registry(c)
        print(json.dumps(result, indent=2))
        return 0
    if argv and argv[0] == "agents":   # the agents and the apps each may use (Connections → Agents)
        from .agent_access import main as agents_main
        return agents_main(argv[1:])
    if argv and argv[:2] == ["hermes", "catch-up"]:   # the owner's Update tap (wizard-os#1485), started detached
        from .hermes_behind import main as catch_up_main
        return catch_up_main(argv[2:])
    if argv and argv[0] == "hermes":
        from .hermes_update import main as hermes_main
        return hermes_main(argv[1:])
    if argv and argv[0] == "restart-notice":   # wizard-os#1650: tell open apps a restart is coming
        from .restart_notice import main as restart_notice_main
        return restart_notice_main(argv[1:])
    if argv and argv[0] == "maintain":
        from .maintain import main as maintain_main
        return maintain_main(argv[1:])
    if argv and argv[0] == "agent-link":
        from .agent_link import main as agent_link_main
        return agent_link_main(argv[1:])
    if argv and argv[0] == "builder-bundle":
        from .builder_bundle import main as bundle_main
        return bundle_main(argv[1:])
    if argv and argv[0] == "verify":   # one fixed pre-install check: build, API round trip, restart, check, screenshots
        from .verify import main as verify_main
        return verify_main(argv[1:])
    if argv and argv[0] in {"new", "check", "install-local", "update-local", "publish", "builder-skill", "package-inline",
                            "build-link"}:
        from .builder import main as builder_main
        return builder_main(argv)
    if argv and argv[0] == "views":
        from .views import main as views_main
        return views_main(argv[1:])
    if argv[:2] == ["disk", "reseal"]:   # wizard-os spec/DISK_ENCRYPTION.md: at the box, asks for root itself
        from . import disk_reseal
        return disk_reseal.main(argv[2:])
    if argv[:2] == ["disk", "drive"]:    # docs/DRIVE_ENCRYPTION.md: the owner himself, in a terminal, as root
        from . import drive_encrypt
        return drive_encrypt.main(argv[2:])
    if argv and argv[0] == "backup":   # docs/BACKUP.md: encrypted backup, restore, move, scheduled backups
        from .backup.cli import main as backup_main
        return backup_main(argv[1:])
    if len(argv) >= 3 and argv[0] == "app" and argv[1] in LIFECYCLE_WANT and not argv[2].startswith("-"):
        res = app_lifecycle(Config(), argv[1], argv[2])
        print(json.dumps(res, indent=2))
        return 1 if res.get("error") else 0
    if argv[:2] == ["app", "update"]:
        # a renamed app moves to its new id instead (#832), in the plain and the flag-first form
        targets = [a for a in argv[2:] if not a.startswith("-")]
        moves = {t: m for t in targets if (m := rename_instead_of_update(Config(), t)) is not None}
        if moves:
            for m in moves.values():
                print(json.dumps(m, indent=2))
            ok = all(m.get("renamed") for m in moves.values())
            argv = [a for a in argv if a not in moves]
            if not [a for a in argv[2:] if not a.startswith("-")]:
                return 0 if ok else 1
            rest = main(argv)
            return rest if ok else 1
    if argv[:2] == ["app", "update"]:
        # #914: never a lower version than the one running, in the plain, flag-first and bulk (--all) forms, unless
        # asked for with --allow-older (wam's own flag: runtipi-cli never sees it)
        allow = "--allow-older" in argv
        argv = [a for a in argv if a != "--allow-older"]
        if not allow:
            lows = _older_updates(Config(), [a for a in argv[2:] if not a.startswith("-")])
            for t, low in lows.items():
                print(f"{t}: the version an update would install ({low[0]}) is older than the installed {low[1]}; "
                      "nothing changed. Add --allow-older to go back on purpose.", file=sys.stderr)
            if lows:
                return 1
    if argv[:2] == ["app", "update"] and len(argv) >= 3 and not argv[2].startswith("-"):
        from . import app_updates   # #1655: fill settings the new version newly requires, like the hourly run
        c = Config()
        res = app_update(c, argv[2], backup="--no-backup" not in argv, allow_host_access="--allow-host-access" in argv,
                         settings=app_updates.settings_step(c, argv[2]))
        print(json.dumps(res, indent=2))
        if res.get("job"):   # #971: Runtipi's update job failed or did not finish: the app kept its version
            return 1
        return 0 if res["status"] == "running" or not res.get("error") else 1
    if argv and argv[0] in RUNTIPI_COMMANDS:
        routed = _graceful_passthrough(argv)
        if routed is not None:
            return routed
        return runtipi_cli(Config().runtipi_root, argv)
    ap = argparse.ArgumentParser(prog="wam", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("query", nargs="?", default=""); s.add_argument("--json", action="store_true")
    i = sub.add_parser("install"); i.add_argument("app"); i.add_argument("--set", action="append", default=[]); i.add_argument("--no-wait", action="store_true")
    i.add_argument("--allow-host-access", action="store_true",
                   help="the owner accepts an app with host networking, privileged mode or the Docker socket")
    cn = sub.add_parser("connections", help="what each app can reach, the gateway path and a live network check")
    cn.add_argument("--json", action="store_true")
    nw = sub.add_parser("network", help="app-to-app networks: reconcile | status | off (rollback) | on | mode open|declared")
    nw.add_argument("action", choices=("reconcile", "status", "off", "on", "allow", "deny", "mode"))
    nw.add_argument("app", nargs="?", help="allow|deny: the app whose host access / foreign networks the owner allows; "
                    "mode: open (everything connected unless you disconnect it) or declared")
    nw.add_argument("--dry-run", action="store_true"); nw.add_argument("--json", action="store_true")
    nw.add_argument("--no-restart", action="store_true", help="never restart an app (report it instead)")
    u = sub.add_parser("uninstall"); u.add_argument("id"); u.add_argument("--force", action="store_true")
    u.add_argument("--delete-data", action="store_true", help="also delete the app's data (kept by default)")
    sl = sub.add_parser("slots"); sl.add_argument("--json", action="store_true")
    sub.add_parser("bootstrap")
    rc = sub.add_parser("recover", help="start the shell / Agent Service and recorded-running apps whose containers are missing")
    rc.add_argument("--running", action="append", default=[], help="app URN recorded running before this rerun")
    sub.add_parser("runtipi-start", help="start the App Manager container (runtipi) when it is down (WAM#1165)")
    sm = sub.add_parser("stock-move", help="move this box between the App Manager and stock Runtipi (wizard-os#822; "
                        "the installer runs it)")
    sm.add_argument("step", choices=["preflight", "check", "to-stock", "finish", "undo", "to-fork", "settle"])
    sm.add_argument("--base", help="preflight, check: the Runtipi release the installer brings this box to first (#1918)")
    rb = sub.add_parser("runtipi-base", help="bring an older Runtipi base (runtipi-cli and its files) to this release; "
                        "the installer runs it, then recreates the runtipi container (#1918)")
    rb.add_argument("version", help="vX.Y.Z")
    hl = sub.add_parser("host-leftovers", help="after a switch from alongside to standard: set the old host Hermes aside, "
                                               "put released host files back (#1920; every update runs it)")
    hl.add_argument("--status", action="store_true", help="only say what is left")
    hl.add_argument("--keep", action="store_true", help="never delete the old host Hermes")
    hl.add_argument("--delete", action="store_true", help="delete it now, once it is set aside")
    hl.add_argument("--put-back", action="store_true", help="return it to its place, and keep it")
    ho = sub.add_parser("hand-overrides", help="retire hand-written app overrides, list the ones that stay (#1582, #1919)")
    ho.add_argument("--dry-run", action="store_true")
    ss = sub.add_parser("shell-split", help="move this box from the wizard-shell bundle to the split Agent Service + shell")
    ss.add_argument("--rollback", action="store_true"); ss.add_argument("--force", action="store_true")
    a = sub.add_parser("apps"); a.add_argument("--json", action="store_true")
    d = sub.add_parser("doctor"); d.add_argument("--fix", action="store_true")
    st = sub.add_parser("standard", help="which installed apps differ from what the Store ships (private images, "
                        "box-only overrides) and why"); st.add_argument("--json", action="store_true")
    sub.add_parser("serve")
    pre = sub.add_parser("prefetch", help="cache recommended images only; never install or start apps")
    pre.add_argument("--private-first", action="store_true",
                     help="cache the apps a private-first box offers first (Tinfoil) instead (WAM#836)")
    sd = sub.add_parser("store-data", help="set up the App Store browse data and Store Get routes for the installed shell")
    sd.add_argument("--dry-run", action="store_true")
    ln = sub.add_parser("links"); ln.add_argument("--json", action="store_true"); ln.add_argument("--dry-run", action="store_true")
    bbp = sub.add_parser("browser-boundary", help="shell-only token for owner routes (wizard-os#133; on for new boxes)")
    bbp.add_argument("action", choices=["status", "on", "off"])
    bbp.add_argument("--no-restart", action="store_true", help="write the settings only; restart the apps yourself")
    bbp.add_argument("--json", action="store_true"); bbp.add_argument("--dry-run", action="store_true")
    pfp = sub.add_parser("private-first", help="WIZARD_PRIVATE_FIRST in the Agent Service env (WAM#759; unset by default)")
    pfp.add_argument("action", choices=["status", "on", "off", "clear"])
    pfp.add_argument("--no-restart", action="store_true", help="write the settings only; restart the apps yourself")
    pfp.add_argument("--json", action="store_true"); pfp.add_argument("--dry-run", action="store_true")
    oe = sub.add_parser("owner-edge", help="serve the owner edge for apps that declare owner_proof (systemd unit)")
    oe.add_argument("action", choices=["serve"])
    opp = sub.add_parser("owner-proof", help="owner proof keys for apps that declare owner_proof (spec OWNER_PROOF.md)")
    opp.add_argument("action", choices=["status", "provision"]); opp.add_argument("app", nargs="?")
    opp.add_argument("--adopt-proof", help="existing private 32-byte proof key to keep (migration)")
    opp.add_argument("--adopt-wrap", help="existing app wrap key file to keep (migration; read inside a container)")
    opp.add_argument("--image", help="image for the key-copy container (default: the recipe's main image)")
    opp.add_argument("--json", action="store_true"); opp.add_argument("--dry-run", action="store_true")
    tr = sub.add_parser("troubleshooter", help="install/update the native Troubleshooter (/troubleshoot/) for this box")
    tr.add_argument("--json", action="store_true"); tr.add_argument("--dry-run", action="store_true")
    trg = tr.add_mutually_exclusive_group()
    trg.add_argument("--report-only", dest="guardian", action="store_false", default=None,
                     help="the guardian only reports what it would fix (saved; kept across updates)")
    trg.add_argument("--act", dest="guardian", action="store_true", default=None,
                     help="the guardian repairs broken links by itself (the default)")
    spg = sub.add_parser("setup-page", help="install/update the first-run setup page the release pins (wizard-setup)")
    spg.add_argument("--json", action="store_true"); spg.add_argument("--dry-run", action="store_true")
    fap = sub.add_parser("fresh-apps", help="install the fresh-install apps due on this box now (WAM#1279, #1281)")
    hh = sub.add_parser("human-handoff", help="Human Handoff for the host agent (on for every host-agent box, wizard-os#775)")
    hh.add_argument("--json", action="store_true")
    hh.add_argument("--ensure", action="store_true", help="install or refresh it now (otherwise the hourly tick does)")
    arp = sub.add_parser("agent-runtime", help="install/update the agent runtime helper (agents, private first) for this box")
    arp.add_argument("--json", action="store_true"); arp.add_argument("--dry-run", action="store_true")
    arp.add_argument("--no-restart", action="store_true", help="write the Agent Service's settings but don't restart it")
    al = sub.add_parser("alongside"); al.add_argument("--detect", action="store_true"); al.add_argument("--off", action="store_true")
    al.add_argument("--hermes-home"); al.add_argument("--shell-port", type=int)
    al.add_argument("--share-history", dest="share_history", action="store_true", default=None)
    al.add_argument("--no-share-history", dest="share_history", action="store_false")
    al.add_argument("--share-sessions", dest="share_sessions", action="store_true", default=None)
    al.add_argument("--no-share-sessions", dest="share_sessions", action="store_false")
    al.add_argument("--refresh-mounts", action="store_true",
                    help="remount Hermes's session files in the Agent Service if Hermes replaced them (the timer)")
    dk = sub.add_parser("disk", help="disk encryption: status (read-only: encrypted, sealed to the security chip, "
                                     "recovery key); reseal (at the box, after a deliberate firmware or Secure "
                                     "Boot change). drive (in a terminal: encrypt a data drive, or set up a new "
                                     "one). wizard-os spec/DISK_ENCRYPTION.md. space: how full the "
                                     "disk is and what uses it")
    dk.add_argument("action", choices=("status", "space")); dk.add_argument("--json", action="store_true")
    dk.add_argument("--check", action="store_true",
                    help="space: clear caches and tell the owner now, as the box does by itself every few minutes "
                         "while the switch wizard/disk-space is on")
    tsh = sub.add_parser("tailscale", help="the box's Tailscale against the minimum safe version (status, default), "
                                           "or update: the owner-safe package upgrade + restart (as administrator)")
    tsh.add_argument("action", nargs="?", choices=("status", "update"), default="status")
    tsh.add_argument("--json", action="store_true")
    phone = sub.add_parser("phone-sync", help="mirror the public phone APK; never installs or restarts anything")
    phone.add_argument("--ensure-timer", action="store_true", help="installer: enable the independent hourly mirror")
    up = sub.add_parser("updates", help="update check, the owner's choice (--ask default, --auto) and channel "
                                        "(--channel latest default, or stable)")
    upg = up.add_mutually_exclusive_group()
    upg.add_argument("--auto", action="store_true"); upg.add_argument("--ask", action="store_true")
    upg.add_argument("--off", action="store_true", help="never check or ask; Check for updates by hand (#1672)")
    upg.add_argument("--apply", action="store_true"); upg.add_argument("--apply-if-auto", action="store_true")
    upg.add_argument("--ensure-timer", action="store_true", help="installer: make the nightly timer match the mode")
    upg.add_argument("--channel", choices=("stable", "latest"),
                     help="latest: every release as soon as it is cut (default); stable: tested releases only")
    up.add_argument("--force", action="store_true", help="with --apply: also update an unpinned (hand-updated) box")
    up.add_argument("--check", action="store_true", help="with --apply-if-auto: decide only (due: true), start nothing")
    up.add_argument("--anyway", action="store_true",
                    help="with --apply/--apply-if-auto: start even while Wizard works on something the update stops")
    up.add_argument("--when-idle", action="store_true",
                    help="with --apply: if Wizard is working, update as soon as it has finished")
    up.add_argument("--when-idle-tick", action="store_true", help=argparse.SUPPRESS)
    upg.add_argument("--tester-tick", action="store_true", help=argparse.SUPPRESS)   # retired timer, wizard-os#1672
    upg.add_argument("--night-tick", action="store_true", help=argparse.SUPPRESS)    # overnight timer, wizard-os#1672
    upg.add_argument("--quick-apply", metavar="VERSION", help=argparse.SUPPRESS)   # the detached quick-update runner
    up.add_argument("--quick-auto", action="store_true", help=argparse.SUPPRESS)
    au = sub.add_parser("app-updates", help="updates for installed apps: check (default), --apply [ids], --auto "
                                             "(default) / --ask, --hold / --unhold <id>")
    aug = au.add_mutually_exclusive_group()
    aug.add_argument("--apply", nargs="*", metavar="APP", help="update now (all due apps, or only these)")
    aug.add_argument("--apply-if-auto", action="store_true", help="the nightly timer")
    wk = sub.add_parser("work", help="what is running on this box (chat replies, agent turns, scheduled jobs, "
                                     "background tasks), and what the next WizardOS update would wait for")
    wk.add_argument("--impact", choices=("none", "ui", "service", "hermes", "os"),
                    help="only what an update that stops this much would wait for")
    fsw = sub.add_parser("feature-switches", help="new-feature switches for this box (For testers only); the same state "
                                                  "as Settings and the WizardOS Tracker")
    fsg = fsw.add_mutually_exclusive_group()
    fsg.add_argument("--on", metavar="ID"); fsg.add_argument("--off", metavar="ID")
    sfb = sub.add_parser("switch-feedback", help="anonymous Try new features counts (switch wizard/try-feature-counts): "
                                                 "what this box sends, or send it now")
    sfb.add_argument("--dry-run", action="store_true", help="print what would be sent, send nothing")
    sfb.add_argument("--force", action="store_true", help="send even when nothing changed since the last send")
    arp = sub.add_parser("agent-restart", help="a waiting Agent Service restart (it waits for running chats): "
                                               "status, or wait [--minutes N] / now / cancel")
    arp.add_argument("action", nargs="?", default="status", choices=("status", "wait", "now", "cancel"))
    arp.add_argument("--minutes", type=int, default=None)
    aug.add_argument("--auto", action="store_true"); aug.add_argument("--ask", action="store_true")
    aug.add_argument("--hold", metavar="APP"); aug.add_argument("--unhold", metavar="APP")
    aug.add_argument("--ensure-timer", action="store_true")
    au.add_argument("--dry-run", action="store_true", help="with --apply: list what would be updated")
    rn = sub.add_parser("app-rename", help="move an installed app to the new id its source publishes "
                                           "(wizard.md renamed_from); no args: list the renames that are due")
    rn.add_argument("old", nargs="?"); rn.add_argument("new", nargs="?")
    rn.add_argument("--dry-run", action="store_true", help="check and show the plan; change nothing")
    rn.add_argument("--repo", metavar="OWNER/NAME", help="take the new release from this repo (the app moved to its own "
                                                         "repo); default: the old app's own source")
    args = ap.parse_args(argv)
    if args.cmd == "disk" and args.action == "space":
        from . import disk_space
        return disk_space.command(Config(), args.check, args.json)
    if args.cmd == "disk":
        from . import disk
        res = disk.status(registry.home())
        res["disks"] = disk.health_rows(registry.home())
        print(json.dumps(res, indent=2) if args.json else disk.describe(res))
        return 0
    if args.cmd == "app-rename":
        from . import app_rename
        c = Config()
        res = (app_rename.migrate(c, args.old, args.new, dry_run=args.dry_run, repo=args.repo) if args.old
               else {"due": app_rename.due(c)})
        print(json.dumps(res, indent=2))
        return 1 if res.get("error") else 0
    if args.cmd == "tailscale":
        from . import tailscale_health
        return tailscale_health.main([args.action] + (["--json"] if args.json else []))
    if args.cmd == "phone-sync":
        from . import phone_sync
        c = Config()
        try:
            outcome = (phone_sync.ensure_timer(c.home, c.runtipi_root) if args.ensure_timer
                       else phone_sync.run(c.home, c.runtipi_root))
        except OSError:
            print("phone-sync failed:timer_setup")
            return 1
        print(f"phone-sync {outcome}")
        return 0
    if args.cmd == "work":
        from . import work
        items = work.inventory()
        print(json.dumps(work.blocking(items, args.impact) if args.impact else items, indent=2))
        return 0
    if args.cmd == "agent-restart":
        from . import graceful_restart as gr
        try:
            res = gr.status() if args.action == "status" else gr.choose(args.action, args.minutes)
        except ValueError as e:
            print(json.dumps({"error": str(e)}, indent=2)); return 1
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "switch-feedback":
        from . import switch_feedback
        res = switch_feedback.tick(force=args.force, dry_run=args.dry_run)
        print(json.dumps(res, indent=2))
        return 1 if res.get("error") else 0
    if args.cmd == "feature-switches":
        from . import feature_switches as fs
        try:
            res = (fs.set_switch(args.on, True) if args.on else fs.set_switch(args.off, False) if args.off
                   else fs.listing())
        except fs.SwitchError as e:
            print(json.dumps({"error": str(e)}, indent=2)); return 1
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "updates" and args.quick_apply:
        from . import quick_update
        res = quick_update.run(args.quick_apply, auto=args.quick_auto)
        print(json.dumps(res, indent=2))
        return 0 if res.get("done") or res.get("fallback") else 1
    if args.cmd == "fresh-apps":
        res = fresh_apps_now()
        print(json.dumps(res or {"installed": [], "failed": {}}, indent=2))
        return 1 if (res or {}).get("failed") else 0
    if args.cmd == "human-handoff":
        from . import human_handoff as hh_
        res = hh_.ensure() if args.ensure else hh_.status()
        print(json.dumps(res, indent=2) if args.json else hh_.describe(res))
        return 1 if res.get("state") in ("failed", "error") else 0
    if args.cmd == "app-updates":
        from . import app_updates as au_
        if args.apply_if_auto:              # the hourly tick also sends Try new features counts (off by default; #701)
            from . import switch_feedback
            switch_feedback.tick()
            from . import human_handoff     # and keeps Human Handoff installed for the host agent (wizard-os#775)
            human_handoff.tick()
            from . import phone_sync        # and puts back a missing phone-sync timer, telling the owner (WAM#1242)
            phone_sync.timer_tick()
            try:                            # and catches up a fresh-install app's every_box row (WAM#1281)
                fresh_apps_now()
            except Exception as e:  # noqa: BLE001 - never stops the update tick
                print(f"note: fresh-install apps not checked ({str(e)[:160]})", file=sys.stderr)
        res = (au_.set_mode("auto") if args.auto else au_.set_mode("ask") if args.ask
               else au_.hold(args.hold) if args.hold else au_.hold(args.unhold, False) if args.unhold
               else au_.ensure_timer() if args.ensure_timer else au_.apply_if_auto() if args.apply_if_auto
               else au_.apply(only=args.apply or None, dry_run=args.dry_run) if args.apply is not None
               else au_.status(refresh=True))
        print(json.dumps(res, indent=2))
        return 1 if res.get("error") or res.get("failed") else 0
    if args.cmd == "updates":
        from . import updates
        if args.force and not args.apply:
            print("--force only goes with --apply", file=sys.stderr)
            return 2
        if args.check and not args.apply_if_auto:
            print("--check only goes with --apply-if-auto", file=sys.stderr)
            return 2
        res = (updates.set_channel(args.channel) if args.channel
               else updates.set_mode("auto") if args.auto else updates.set_mode("ask") if args.ask
               else updates.set_mode("off") if args.off
               else updates.apply(force=args.force, anyway=args.anyway, when_idle=args.when_idle) if args.apply
               else updates.apply_if_auto(check=args.check, anyway=args.anyway) if args.apply_if_auto
               else updates.when_idle_tick() if args.when_idle_tick
               else updates.tester_tick() if args.tester_tick
               else updates.night_tick() if args.night_tick
               else updates.ensure_timer() if args.ensure_timer else updates.status(fresh=True))
        print(json.dumps(res, indent=2))
        return 1 if res.get("error") else 0
    c = Config()
    try:
        if args.cmd == "search":
            hits = index.search(c.index, args.query)
            print(json.dumps(hits, indent=2) if args.json else "\n".join(
                f"{h['id']:<20} {h['category']:<10} {h['repo']:<40} {h['summary']}" for h in hits) or "no matches")
        elif args.cmd == "install":
            print(json.dumps(cli_install_links(c, install_with_retry(c, args.app, _sets(args.set), wait=not args.no_wait,
                                                                     allow_host_access=args.allow_host_access)),
                             indent=2))
        elif args.cmd == "connections":
            from . import network
            rep = network.report(c)
            print(json.dumps(rep, indent=2) if args.json else network.describe(rep))
            return 0 if rep.get("ok") else 1
        elif args.cmd == "network":
            from . import network
            if args.action == "status":
                rep = network.report(c)
                print(json.dumps(rep, indent=2) if args.json else network.describe(rep))
                return 0 if rep.get("ok") else 1
            if args.action == "mode":
                if args.app not in (None, *network.MODES):
                    raise SystemExit("usage: wam network mode [open|declared]")
                rt = c.runtipi()
                if args.app is None:   # show it
                    print(network.connection_mode(network.connection_state(c, rt)))
                    return 0
                # The owner's choice lives with the other connection decisions, behind the App Manager's owner sign-in.
                st = rt.req("POST", "/apps/wizard/connection-mode", {"mode": args.app})
                res = network.reconcile(c, rt, restart=not args.no_restart,
                                        restart_fn=lambda a: app_lifecycle(c, "restart", a))
                write_registry(c)
                print(json.dumps({"mode": (st or {}).get("mode") if isinstance(st, dict) else None,
                                  "networks": _net_brief(res)}, indent=2))
                return 1 if res.get("errors") else 0
            if args.action in ("allow", "deny"):
                if not args.app:
                    raise SystemExit(f"usage: wam network {args.action} <app>")
                if args.action == "allow" and args.app not in network.host_access_allowed(c.home):
                    from . import host_access_gate as gate
                    if gate.enabled(c.home):
                        risks = host_access_risks(c, args.app, "installed")
                        if not gate.consume(c.home, args.app, risks, "allow", recipe_hash(c, args.app, "installed")):
                            raise SystemExit(gate.refusal(args.app, risks, "allow"))
                network.set_host_access_allowed(c.home, args.app, args.action == "allow")
                stopped = None
                if args.action == "deny" and host_access_risks(c, args.app, "installed"):
                    # the running containers still have the access the owner just took back: stop the app (its
                    # next start is refused by the install/start gates until it is allowed again)
                    rt = c.runtipi()
                    if args.app in installed_ids(rt):
                        stopped = app_lifecycle(c, "stop", args.app)
                res = network.reconcile(c, restart=not args.no_restart,
                                        restart_fn=lambda a: app_lifecycle(c, "restart", a))
                print(json.dumps({"app": args.app, "host_access_allowed": args.action == "allow",
                                  **({"stopped": stopped} if stopped is not None else {}),
                                  "networks": _net_brief(res)}, indent=2))
                return 1 if res.get("errors") or (isinstance(stopped, dict) and stopped.get("error")) else 0
            mode = None if args.action == "reconcile" else args.action == "on"
            if mode is not None and not args.dry_run:
                network.set_enabled(c.home, mode)   # a dry run previews the mode without saving it
            res = network.reconcile(c, apply=not args.dry_run, restart=not args.no_restart,
                                    restart_fn=lambda a: app_lifecycle(c, "restart", a), on=mode)
            if not args.dry_run:
                write_registry(c)
            print(json.dumps(res, indent=2))
            return 1 if res.get("errors") else 0
        elif args.cmd == "uninstall":
            print(json.dumps(uninstall(c, args.id, force=args.force, delete_data=args.delete_data), indent=2))
        elif args.cmd == "slots":
            rows = slots.table(write_registry(c))
            print(json.dumps(rows, indent=2) if args.json else "\n".join(
                f"{r['name']:<20} {(r['active'] or '-'):<20} {r['state']:<15} default {r['default_app'] or '(none yet)'}"
                + ("  required" if r["required"] else "") for r in rows))
        elif args.cmd == "bootstrap":
            boot = bootstrap(c)
            if (boot.get("browser_boundary") or {}).get("on") or (boot.get("browser_boundary") or {}).get("switched_off"):
                # wizard-os#133: switched on (or WAM#1043 back off) just now; `wam serve` must follow
                from . import browser_boundary as _bb
                boot["browser_boundary"]["serve"] = _bb.restart_serve()
            print(json.dumps(boot, indent=2))
            if boot.get("failed") or runtime_failed(boot.get("agent_runtime") or {}):
                return 1
        elif args.cmd == "prefetch":
            from . import recommended
            print(json.dumps(recommended.prefetch_private_first(c) if args.private_first else recommended.prefetch(c),
                             indent=2))
        elif args.cmd == "recover":
            print(json.dumps(recover(c, args.running), indent=2))
        elif args.cmd == "stock-move":
            return stock_move_cmd(c, args.step, base=args.base)
        elif args.cmd == "runtipi-base":
            from . import runtipi_base
            try:
                print(json.dumps(runtipi_base.upgrade(c.runtipi_root, c.home, args.version), indent=2))
            except runtipi_base.BaseRefused as e:
                print(str(e), file=sys.stderr)
                return 2
        elif args.cmd == "runtipi-start":
            from . import runtipi_up
            res = runtipi_up.start(c.home, c.runtipi_root)
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        elif args.cmd == "hand-overrides":
            print(json.dumps(hand_overrides_step(c, c.runtipi(), dry_run=args.dry_run), indent=2))
        elif args.cmd == "host-leftovers":
            res = host_leftovers.choose(c, args.put_back) if args.keep or args.put_back \
                else host_leftovers.delete_now(c, c.runtipi()) if args.delete \
                else host_leftovers.describe(c.home) if args.status else host_leftovers.step(c, c.runtipi())
            print(json.dumps(res or {"left": []}, indent=2))
        elif args.cmd == "shell-split":
            print(json.dumps(shell_split(c, rollback=args.rollback, force=args.force), indent=2))
        elif args.cmd == "apps":
            reg = write_registry(c)
            print(json.dumps(reg, indent=2) if args.json else "\n".join(
                f"{x['id']:<20} {x['status'] or '?':<9} {(x['mcp'] or {}).get('url', '')}" for x in reg["apps"]) or "nothing installed")
        elif args.cmd == "standard":
            from . import standard
            res = standard.check(c.runtipi_root, c.home, c.index)
            print(json.dumps(res, indent=2) if args.json else standard.describe(res))
            return 1 if res["custom"] else 0
        elif args.cmd == "doctor":
            from .bundle_delegate import in_agent_container
            if not in_agent_container():   # the agent's container has no box API token to create
                c.api_token()
            res = doctor(c, fix=args.fix)
            for n, ok, det in res:
                print(f"{'N/A ' if ok is None else 'PASS' if ok else 'FAIL'}  {n}  {det}")
            return 0 if all(ok is not False for _, ok, _ in res) else 1
        elif args.cmd == "store-data":
            res = store_data_cmd(c, apply=not args.dry_run)
            print(json.dumps(res, indent=2))
            return 0 if res.get("state") in ("ready", "skipped") else 1
        elif args.cmd == "alongside" and args.refresh_mounts:
            res = refresh_session_mounts(c)
            print(json.dumps(res))
            return 1 if res.get("state") == "error" else 0
        elif args.cmd == "alongside":
            res = alongside_cmd(c, args.detect, args.off, args.hermes_home, args.shell_port, args.share_history,
                                args.share_sessions)
            print(json.dumps(res, indent=2))
            if args.detect:
                return 0 if res["found"] else 3
            if args.off and set(res.get("errors") or {}) - {"app-manager"}:
                return 1
        elif args.cmd == "troubleshooter":
            from . import troubleshooter
            res = troubleshooter.install(c.home, c.runtipi_root, apply=not args.dry_run, guardian=args.guardian)
            print(json.dumps(res, indent=2) if args.json else troubleshooter.describe(res))
            return 1 if res["state"] in ("failed", "degraded") else 0
        elif args.cmd == "setup-page":
            from . import setup_page
            res = setup_page.install(c.home, apply=not args.dry_run)
            print(json.dumps(res, indent=2) if args.json else setup_page.describe(res))
            return 1 if res["state"] == "failed" else 0
        elif args.cmd == "agent-runtime":
            return agent_runtime_cmd(c, args)
        elif args.cmd == "browser-boundary":
            return browser_boundary_cmd(c, args)
        elif args.cmd == "private-first":
            return private_first_cmd(c, args)
        elif args.cmd == "owner-edge":
            from . import owner_edge
            owner_edge.run(c.home, app_status=owner_edge.AppStatus(c.runtipi_root, STORE))
            return 0
        elif args.cmd == "owner-proof":
            from . import owner_proof
            if args.action == "status":
                rows = owner_proof.status(c, json.loads((c.home / "apps.json").read_text()))
                print(json.dumps(rows, indent=2) if args.json else "\n".join(
                    f"{r['app']}: keys {'ok' if r['edge_key'] and r['app_keys'] else 'missing'}, "
                    f"edge {'running' if r['edge'] else 'not running'}" for r in rows) or "No app declares owner_proof.")
                return 0
            if not args.app:
                raise SystemExit("wam owner-proof provision <app>")
            res = owner_proof.provision(c, args.app, store=STORE, dry_run=args.dry_run, image=args.image,
                                        adopt_proof=Path(args.adopt_proof) if args.adopt_proof else None,
                                        adopt_wrap=Path(args.adopt_wrap) if args.adopt_wrap else None)
            print(json.dumps(res, indent=2))
            return 0
        elif args.cmd == "links":
            from . import links
            if args.dry_run:
                rt = Runtipi.from_install(c.runtipi_root)  # no operator creation or registry writes on a dry run
                reg = registry.build(rt.installed(), STORE, c.host_ip(), c.runtipi_root,
                                     owner_proof_enabled=_owner_proof_enabled(c.home))
            else:
                known = links.registry_addresses(c.home)   # before write_registry can replace them with loopback
                reg = write_registry(c)
            res = links.publish(reg, c.home, links.shell_ids(reg), apply=not args.dry_run, api_port=c.port,
                                known=None if args.dry_run else known)
            if not args.dry_run:
                # The installer calls links last. Rebuild/share after publishing,
                # otherwise a fresh Agent Service still receives loopback URLs.
                write_registry(c)
                # WAM#1279: an app the installer put on the box before the tailnet sign-in trusts its address now
                given = address_fresh_apps(c)
                if given:
                    print(f"note: Wizard's address given to {len(given)} app(s) installed before the sign-in",
                          file=sys.stderr)
            print(json.dumps(res, indent=2) if args.json else links.describe(res))
            return 0 if not res["errors"] else 1
        elif args.cmd == "serve":
            from . import browser_boundary as _bb, recommended
            if _bb.apply_box_state(c.home):   # wizard-os#133: `wam browser-boundary on` gates this process too
                print("browser boundary on: owner routes need the shell token", flush=True)
            recommended.resume(c)
            Handler.cfg, Handler.token = c, c.api_token()
            StoreHandler.cfg = c
            try:
                from . import store_install
                ssrv = ThreadingHTTPServer(("127.0.0.1", store_install.PORT), StoreHandler)
                threading.Thread(target=ssrv.serve_forever, daemon=True).start()
                print(f"store installs on 127.0.0.1:{store_install.PORT} (tailscaled only, owner only)", flush=True)
            except OSError as e:
                print(f"note: store install listener not started ({e})", file=sys.stderr)
            if store_install.gateway_proof(c.home):
                try:
                    GatewayStoreHandler.cfg = c
                    gsrv = ThreadingHTTPServer(("127.0.0.1", store_install.GATEWAY_PORT), GatewayStoreHandler)
                    threading.Thread(target=gsrv.serve_forever, daemon=True).start()
                    print(f"gateway store installs on 127.0.0.1:{store_install.GATEWAY_PORT} (proof header, owner only)", flush=True)
                except OSError as e:
                    print(f"note: gateway store install listener not started ({e})", file=sys.stderr)
            start_network_watch(c)
            start_connections_watch(c)
            from . import gateway_keys   # #1832: stock Runtipi opens the gateway's key file on every restart
            gateway_keys.start_watch(c)
            from . import private_folders   # claude-connection#48: and the Claude sign-in folder on every start
            private_folders.start_watch(c)
            from . import agent_builds   # #997: tells the agents' `wam build-link` the shell origin
            agent_builds.start_watch(c)
            from . import runtipi_up   # WAM#1165: the App Manager container comes back when it went down by itself
            runtipi_up.start_watch(c)
            from . import store_routes   # WAM#1392: Store/Updates routes follow a Tailscale sign-in after setup
            store_routes.start_watch(c)
            from . import app_routes   # wizard-calendar#138: an app whose Serve route got lost opens again by itself
            app_routes.start_watch(c)
            from . import tailnet_phones   # wizard-agent-service#1055: Settings > Devices lists the owner's phones
            tailnet_phones.start_watch(c)
            from . import owner_clock   # wizard-os#1948: every app gets the owner's one time zone
            owner_clock.start_watch(c)
            from . import disk_space   # WAM#1887: clear caches and warn the owner before the disk fills (switch)
            disk_space.start_watch(c)
            from . import external_drive   # wizard-os#1949: an external drive for the photos (switch)
            external_drive.start_watch(c)
            srv = ThreadingHTTPServer((c.bind, c.port), Handler)
            print(f"wizard-app-manager API on http://{c.bind}:{c.port} (index {c.index})", flush=True)
            srv.serve_forever()
    except (index.IndexError_, RuntipiError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
