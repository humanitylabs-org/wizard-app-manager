"""Private links: put every installed app that has a page on the owner's tailnet and say where to open it.

Stock Runtipi already gives each app a fixed port on 127.0.0.1. On Tailscale the matching address is
https://<box>.<tailnet>.ts.net:<port>, published with one stock `tailscale serve --bg --https=<port>` per app port
(wizard-app-manager#18). Nothing here invents a proxy, a subpath or a per-app hostname.

Rules:
- Only when Tailscale is connected (BackendState Running). An unpaired box gets no links and a plain explanation.
- Only apps whose wizard.md has a `view:` (a page). Services without a page are never published.
- The App Manager's own admin page stays box-only.
- Never touches Funnel, routes, exit nodes or anyone else's serve entries; an existing entry on a port is left alone.
  The one exception is wam's own Wizard-path route left from an earlier install that now points at another installed
  app (a reinstall that kept the Tailscale state, #1683): that one path is replaced.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

CONFLICT_RECHECK_S = 1.0   # pause before re-reading Serve when a route looks taken (see publish.ensure)
ADMIN_PORTS = {8480, 8443}   # the App Manager itself: box-only
DOCTOR_ROW = "App pages open inside Wizard windows"


def _run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    """Run a tailscale command as this user (works when it is the tailnet operator), else once more with sudo -n
    (the installer's wizard user has passwordless sudo). Never prompts."""
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0 and os.geteuid() != 0 and shutil.which("sudo"):
        q = subprocess.run(["sudo", "-n", *args], capture_output=True, text=True, timeout=timeout)
        if q.returncode == 0 or not p.stdout:
            return q
    return p


def tailnet() -> dict:
    """{'state': BackendState, 'host': 'box.tailnet.ts.net' or ''}; state 'missing' when Tailscale isn't installed."""
    if not shutil.which("tailscale"):
        return {"state": "missing", "host": ""}
    try:
        r = _run(["tailscale", "status", "--json"])
        d = json.loads(r.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"state": "unknown", "host": ""}
    host = ((d.get("Self") or {}).get("DNSName") or "").rstrip(".")
    return {"state": d.get("BackendState") or "unknown", "host": host}


class ServeUnavailable(ValueError):
    """Serve could not be READ this time (timeout, busy tailscaled, half-written answer). It says nothing about the
    routes themselves, so it must never move a published app off its address (see publish: last known good)."""


def serve_status() -> dict:
    """Fail closed: an unreadable Serve configuration is not an empty one."""
    try:
        r = _run(["tailscale", "serve", "status", "--json"])
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ServeUnavailable(f"could not read Tailscale Serve configuration ({type(e).__name__})") from e
    if r.returncode:
        raise ServeUnavailable("could not read Tailscale Serve configuration")
    try:
        d = json.loads(r.stdout or "{}")
    except ValueError as e:
        raise ServeUnavailable("unreadable Tailscale Serve configuration") from e
    if not isinstance(d, dict):
        raise ServeUnavailable("invalid Tailscale Serve configuration")
    return d


def _previous_links(home: Path) -> dict[str, dict]:
    try:
        saved = json.loads((home / "links.json").read_text())
        return {l["id"]: l for l in saved.get("links") or [] if isinstance(l, dict) and l.get("id")}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


@contextlib.contextmanager
def _publish_lock(home: Path):
    """One link refresh at a time per box. Installs run in threads and the CLI, API and network watcher all
    publish; two runs interleaving Serve reads/writes and links.json replacements is how a working app lost
    its Wizard address."""
    home.mkdir(parents=True, exist_ok=True)
    with open(home / ".links.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def route_status(config: dict, host: str, port: int, path: str, target: str) -> str:
    """Only reuse an exact private HTTPS proxy; never take over another handler."""
    tcp = (config.get("TCP") or {}).get(str(port))
    web = (config.get("Web") or {}).get(f"{host}:{port}") or {}
    # Tailscale normalizes /app/ to /app in status JSON.
    handlers = {(key.rstrip("/") or "/"): val for key, val in (web.get("Handlers") or {}).items()}
    path = path.rstrip("/") or "/"
    if (config.get("AllowFunnel") or {}).get(f"{host}:{port}"):
        return "conflict"
    if tcp and not tcp.get("HTTPS"):
        return "conflict"
    if path in handlers:
        return "match" if handlers[path] == {"Proxy": target} else "conflict"
    if tcp and not handlers:
        return "conflict"
    return "missing"


def owner_fronted(config: dict, host: str, port: int, path: str) -> bool:
    """A private (non-Funnel) route the owner pointed at a local Unix-socket gateway, e.g. Messenger's owner ingress.
    wam never replaces it, and it still counts as the app's published address."""
    if (config.get("AllowFunnel") or {}).get(f"{host}:{port}"):
        return False
    web = (config.get("Web") or {}).get(f"{host}:{port}") or {}
    handlers = {(key.rstrip("/") or "/"): val for key, val in (web.get("Handlers") or {}).items()}
    proxy = str((handlers.get(path.rstrip("/") or "/") or {}).get("Proxy") or "")
    return proxy.startswith("unix:/")


_LOOPBACK_PROXY = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})(?:/[^\s]*)?")


def app_ports(reg: dict) -> dict[int, str]:
    """{loopback port: app id} for every app installed on this box (page, health or MCP address)."""
    out: dict[int, str] = {}
    for a in reg.get("apps") or []:
        v = a.get("view") or {}
        for u in (v.get("local"), v.get("url"), a.get("health"), (a.get("mcp") or {}).get("url")):
            m = re.match(r"http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})(?:/|$)", str(u or ""))
            if m and a.get("id"):
                out.setdefault(int(m[1]), a["id"])
    return out


def stale_route(config: dict, host: str, port: int, path: str, target: str, ports: dict[int, str]) -> str:
    """The proxy at `path` when it is wam's own Wizard-path route from an earlier install that now points at another
    installed app (wizard-app-manager#1683: a reinstall that keeps the Tailscale state brings back the last install's
    /<app>/ routes, and this install handed the ports out in a different order). '' for anything else: an owner's
    gateway (Unix socket), Funnel, or a port no installed app of this box uses is never taken over."""
    if (config.get("AllowFunnel") or {}).get(f"{host}:{port}"):
        return ""
    if not ((config.get("TCP") or {}).get(str(port)) or {}).get("HTTPS"):
        return ""
    web = (config.get("Web") or {}).get(f"{host}:{port}") or {}
    handlers = {(key.rstrip("/") or "/"): val for key, val in (web.get("Handlers") or {}).items()}
    key = path.rstrip("/") or "/"
    if key == "/" or set(handlers.get(key) or {}) != {"Proxy"}:
        return ""
    proxy = str(handlers[key]["Proxy"])
    m, want = _LOOPBACK_PROXY.fullmatch(proxy), _LOOPBACK_PROXY.fullmatch(target)
    if not m or not want or m[1] == want[1]:
        return ""
    return proxy if int(m[1]) in ports else ""


# An app mid-restart (or mid-update) is still installed and comes straight back: keep its page published. The
# registry is often written while an app is restarting (the network watcher rewrites it after every start), and
# dropping the app here for that moment took a published app (and, when it was the shell, every same-origin path)
# off links.json, so the shell got its raw port back as the view and could no longer open it in a window.
LIVE_STATUSES = (None, "running", "starting", "restarting", "updating")


def pages(reg: dict) -> list[dict]:
    """Installed apps with a page: id, name, category, local port and path, from apps.json."""
    out = []
    for a in reg.get("apps") or []:
        v = a.get("view") or {}
        url = v.get("local") or v.get("url") or ""
        if not url.startswith("http://") or a.get("status") not in LIVE_STATUSES:
            continue
        hostport, _, path = url[len("http://"):].partition("/")
        port = hostport.rpartition(":")[2]
        if hostport.rpartition(":")[0] not in ("127.0.0.1", "localhost", "[::1]"):
            continue
        if not port.isdigit() or not 1 <= int(port) <= 65535 or int(port) in ADMIN_PORTS:
            continue
        out.append({"id": a["id"], "name": a.get("name") or a["id"], "category": a.get("category"),
                    "port": int(port), "path": "/" + path})
    return out


def shell_first(rows: list[dict], shell_ids: set[str]) -> list[dict]:
    return sorted(rows, key=lambda r: (r["id"] not in shell_ids, r["category"] != "interface", r["name"].lower()))


def gateway_paths(home: Path | None = None) -> dict[str, dict]:
    """Apps that declare a path on the Wizard origin (private test catalog `gateway`), e.g. /wisdom/. They are opened
    inside the shell at that path, so they share its origin (and its /wizard-os-home/core/app-client.js).
    Paths published before are kept (from links.json), so a later run without WAM_PRIVATE_CATALOG set (the API
    service, an installer re-run) doesn't move the app back to a port of its own."""
    # First-party defaults must work on a fresh box, without a private catalog
    # or a links.json copied from somebody else's installation.
    defaults = json.loads(Path(__file__).with_name("defaults.json").read_text())["slots"]
    # `local_path` is where the installed recipe itself serves the page: the gateway path when the prefix is kept
    # (Files at /files/), the root when it is stripped (Connected accounts serves at / behind /connected-accounts/;
    # comparing that root against the gateway path dropped its Wizard path, wizard-connectors#63).
    out = {d["app"]: {"path": d["gateway"]["path"], "strip": (strip := d["gateway"].get("strip_prefix", True) is not False),
                      "local_path": "/" if strip else d["gateway"]["path"]}
           for d in defaults.values() if d.get("app") and d.get("gateway")}
    if home:
        try:
            for l in json.loads((home / "links.json").read_text()).get("links") or []:
                o = str(l.get("open") or "")
                if l.get("gateway_implicit"):   # recomputed from the installed recipe on every run
                    continue
                if l.get("id") and o.startswith("/") and o.endswith("/") and l.get("gateway_strip") is not None:
                    out[l["id"]] = {"path": o, "strip": bool(l["gateway_strip"])}
        except (OSError, ValueError, AttributeError):
            pass
    try:
        from . import test_catalog
        rows = test_catalog.load()
    except (OSError, ValueError, KeyError, TypeError):
        return out
    for a in rows:
        g = a.get("gateway") or {}
        path = str(g.get("path") or "")
        if path.startswith("/") and path.endswith("/") and path.strip("/").replace("-", "").isalnum():
            out[a["id"]] = {"path": path, "strip": g.get("strip_prefix", True) is not False}
    return out


# Shell paths a same-origin app route must never shadow (the shell answers them through its own `/` proxy).
RESERVED_PATHS = {"wizard-os-home", "wizard", "api", "mcp", "v1", "troubleshoot", "login", "logout", "assets",
                  "static", "fonts", "health", "healthz"}


def implicit_gateway(row: dict, shell_ids: set[str], declared: dict | None = None) -> dict | None:
    """Same-origin path for an installed app page that has no gateway of its own (wizard-app-manager: Store apps
    open inside Wizard on fresh boxes). The shell only opens views on its own origin, so every app page also gets a
    path on the shell's tailnet origin, exactly like the alongside gateway: a recipe whose view lives at the root is
    served at /<id>/ with the prefix stripped, and a recipe that declares its own `view.path` (e.g. /files/) is served
    at that path unchanged (strip_prefix false). The agent dashboard (category `agent`) keeps its own port: it uses
    root-absolute URLs. Returns None when the app should keep only its own port."""
    if declared or row["id"] in shell_ids or row.get("category") == "agent":
        return None
    path = row["path"] if row["path"].endswith("/") else row["path"] + "/"
    if path == "/":
        path, strip = f"/{row['id']}/", True
    else:
        strip = False
    top = path.strip("/").split("/")[0]
    if not top or top in RESERVED_PATHS or not path.strip("/").replace("-", "").replace("/", "").isalnum():
        return None
    return {"path": path, "strip": strip, "implicit": True}


def gateway_shell_ports(config: dict, host: str, shell_port: int) -> list[int]:
    """Owner-configured shell aliases, never arbitrary ports supplied by a browser."""
    import re
    from .store_install import PREFIX, PORT
    ports = {shell_port}
    for authority, site in (config.get("Web") or {}).items():
        name, _, port = authority.rpartition(":")
        if name != host or not port.isdigit() or not 1 <= int(port) <= 65535:
            continue
        if (config.get("AllowFunnel") or {}).get(authority) or not (config.get("TCP", {}).get(port) or {}).get("HTTPS"):
            continue
        handlers = site.get("Handlers") or {}
        root = (handlers.get("/") or {}).get("Proxy", "")
        if root == f"http://127.0.0.1:{shell_port}" or (
            re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", root) and
            (handlers.get(PREFIX) or {}).get("Proxy") == f"http://127.0.0.1:{PORT}"
        ):
            ports.add(int(port))
    return sorted(ports)


def publish(reg: dict, home: Path, shell_ids: set[str] | None = None, apply: bool = True,
            api_port: int = 7790, known: dict[str, str] | None = None) -> dict:
    """Serve each app page on the tailnet (when connected) and write home/links.json. Returns the result.
    `known`: same-origin addresses the registry held before the caller rebuilt it (registry_addresses)."""
    if not apply:
        return _publish(reg, home, shell_ids, apply, api_port, known)
    with _publish_lock(home):
        return _publish(reg, home, shell_ids, apply, api_port, known)


def shell_ids(reg: dict) -> set[str]:
    """The apps that are the Wizard itself (shell, Agent Service), never opened as an app page."""
    from .cli import is_shell
    return {a["id"] for a in reg.get("apps") or [] if is_shell(a, a["id"])}


def republish(home: Path, api_port: int = 7790) -> dict | None:
    """Publish the already published apps again, for a route that got lost (app_routes.py); None without a registry.
    It is read under the lock: an install that just finished publishing is in it, so its app can't be dropped here.
    An app still at its loopback address was never published; that stays up to its install or `wam links`. An
    installed app this run doesn't publish (stopped) keeps its saved link, so it still opens once it is started."""
    with _publish_lock(home):
        try:
            reg = json.loads((home / "apps.json").read_text())
        except (OSError, ValueError):
            return None
        prev = _previous_links(home)
        reg["apps"] = [a for a in reg.get("apps") or [] if a["id"] in prev
                       or not str((a.get("view") or {}).get("url") or "").startswith("http://")]
        return _publish(reg, home, shell_ids(reg), True, api_port, keep_unlisted=True)


def registry_addresses(home: Path) -> dict[str, str]:
    """Same-origin launcher addresses in the owner's apps.json right now ({id: "/messenger/"}). Callers that rebuild
    the registry before publishing (write_registry replaces view.url with loopback when links.json is missing) read
    this first and hand it to publish(known=...)."""
    out: dict[str, str] = {}
    try:
        for a in json.loads((home / "apps.json").read_text()).get("apps") or []:
            url = str(((a or {}).get("view") or {}).get("url") or "")
            if a.get("id") and url.startswith("/") and not url.startswith("//"):
                out[a["id"]] = url
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return out


def _same_origin_before(home: Path, prev: dict[str, dict], known: dict[str, str] | None) -> dict[str, dict]:
    """Apps that already open at a path on the Wizard origin (/messenger/): the last links.json, else the registry's
    view.url (as the caller saw it before rebuilding the registry, or as apps.json holds it now)."""
    out = {i: l for i, l in prev.items() if str(l.get("open") or "").startswith("/")}
    for app_id, url in {**registry_addresses(home), **(known or {})}.items():
        if app_id not in out:
            out[app_id] = {"id": app_id, "open": url}
    return out


def _publish(reg: dict, home: Path, shell_ids: set[str] | None, apply: bool, api_port: int,
             known: dict[str, str] | None = None, keep_unlisted: bool = False) -> dict:
    prev = _previous_links(home)
    before = _same_origin_before(home, prev, known)
    ts = tailnet()
    rows = shell_first(pages(reg), shell_ids or set())
    gw = gateway_paths(home)
    result: dict = {"provider": "tailscale", "state": ts["state"], "host": ts["host"], "links": [], "errors": {}}
    ports = app_ports(reg)
    if ts["state"] != "Running" or not ts["host"]:
        from .own_address import plain_note   # wizard-app-manager#1278: say what does and doesn't open until then
        result["note"] = plain_note()
    else:
        sids = shell_ids or set()
        shell_port = next((r["port"] for r in rows if r["id"] in sids), None)
        # The shell is installed but not in this run's pages (mid-update, briefly stopped): its routes are untouched,
        # so apps that opened inside Wizard keep their same-origin address instead of falling back to raw ports.
        shell_away = shell_port is None and any(a.get("id") in sids for a in reg.get("apps") or [])

        def keep_previous(r: dict, why: str) -> bool:
            """Last known good: an app that already opened at a Wizard path keeps it when this run could not
            confirm it for a reason that says nothing about the route (Serve unreadable, shell away)."""
            p = prev.get(r["id"])
            if not p or not str(p.get("open") or "").startswith("/"):
                return False
            result["links"].append({**p, "port": r["port"], "kept": why})
            result.setdefault("kept", {})[r["id"]] = why
            return True

        def hold_address(r: dict, why: str) -> bool:
            """Never silently downgrade: an app that already opens at a Wizard path keeps that address when this
            run could not confirm the route for ANY reason (a different handler on the path, Serve refusing the
            write, a readback mismatch). A raw port can't open inside a Wizard window, and for an app behind an
            owner gateway (Messenger's ingress) it is a dead screen. The conflicting handler is left untouched and
            the problem is recorded in `errors`, so `wam links`, doctor and the guardian report it; the next
            refresh after the route is fixed publishes the app normally again."""
            p = before.get(r["id"])
            if not apply or not shell_port or not p:
                return False
            link = {**r, **{k: v for k, v in p.items() if k not in ("url", "port")}, "port": r["port"],
                    "url": f"https://{ts['host']}:{shell_port}{p['open']}", "kept": "route conflict"}
            result["links"].append(link)
            result.setdefault("kept", {})[r["id"]] = "route conflict"
            result["errors"][r["id"]] = f"kept {p['open']}: {why}"[:300]
            return True

        def no_wizard_path(r: dict, path: str, why: str) -> None:
            """The app has a page but no path on the Wizard's own origin, so the shell can't open it in a window
            (its frame-src allows that origin only): say so in plain words for `wam doctor` and the shell."""
            detail = "another Tailscale Serve route already uses it" if "differs" in why else why
            result.setdefault("not_in_wizard", {})[r["id"]] = (
                f"{path} on this Wizard's address is not available ({detail}), so it opens only at its own port")[:300]

        def ensure(publish_port: int, path: str, target: str, set_path: bool) -> None:
            """Publish one private route, or raise ValueError; an existing different route is never replaced, except
            wam's own stale route from an earlier install (stale_route)."""
            config = serve_status()
            status = route_status(config, ts["host"], publish_port, path, target)
            if status == "conflict" and not owner_fronted(config, ts["host"], publish_port, path):
                # Re-read once before giving up: a read taken while Serve is being rewritten (another route being
                # added) can miss the owner's gateway, and a false conflict moves the app onto its raw port.
                time.sleep(CONFLICT_RECHECK_S)
                config = serve_status()
                status = route_status(config, ts["host"], publish_port, path, target)
            if status == "conflict" and owner_fronted(config, ts["host"], publish_port, path):
                return  # the owner put an authenticating gateway in front of this app; keep it and its link
            old = stale_route(config, ts["host"], publish_port, path, target, ports) if set_path else ""
            if status == "conflict" and old:
                # wam's own route from the last install, now pointing at another app: take just that path back.
                p = _run(["tailscale", "serve", f"--https={publish_port}", f"--set-path={path}", "off"], 60)
                if p.returncode != 0:
                    why = (p.stderr or p.stdout).strip() or "Tailscale Serve failed"
                    raise ValueError(f"could not replace the old Serve route on {publish_port}{path}: {why}")
                now = ports[int(_LOOPBACK_PROXY.fullmatch(old)[1])]
                result.setdefault("replaced", {})[f"{publish_port}{path}"] = f"{old} (now {now})"
                status = route_status(serve_status(), ts["host"], publish_port, path, target)
            if status == "conflict":
                raise ValueError(f"existing Serve route on {publish_port}{path} differs; left untouched")
            if status == "missing":
                args = ["tailscale", "serve", "--bg", f"--https={publish_port}"]
                if set_path:
                    args.append(f"--set-path={path}")
                p = _run([*args, target], 60)
                if p.returncode != 0:
                    raise ValueError((p.stderr or p.stdout).strip() or "Tailscale Serve failed")
                if route_status(serve_status(), ts["host"], publish_port, path, target) != "match":
                    raise ValueError("Serve route readback did not match requested private proxy")

        from . import owner_proof
        proofs = owner_proof.declared(reg) if owner_proof.enabled(home) else {}
        for r in rows:
            if shell_away and keep_previous(r, "shell restarting"):
                continue
            unreadable = False   # this row hit ServeUnavailable: no verdict about its routes
            skipped = ""         # why the shell-origin route could not be confirmed
            g = gw.get(r["id"]) if shell_port else None
            # Old release-pinned recipes still serve at /. Do not route those
            # through /files/ until their matching app update is installed.
            if g and g.get("local_path") and r["path"] != g["local_path"]:
                g = None
            implicit = implicit_gateway(r, sids, gw.get(r["id"])) if shell_port and not g else None
            port = int(shell_port or r["port"]) if g else int(r["port"])
            path = g["path"] if g else "/"
            target = f"http://127.0.0.1:{r['port']}" + (g["path"] if g and not g["strip"] else "")
            if g and r["id"] in proofs:
                # Same rule as the implicit Wizard path below: through the owner edge, or left as it was.
                edge = owner_proof.edge_target(home, r["id"])
                if edge is None or not g["strip"]:
                    result["errors"][r["id"]] = "owner edge not running; Wizard path left as it was"
                    keep_previous(r, "owner edge unavailable")
                    continue
                target = edge
            if apply:
                try:
                    publish_ports = gateway_shell_ports(serve_status(), ts["host"], port) if g else [port]
                except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                    result["errors"][r["id"]] = str(e)[:200]
                    if isinstance(e, ServeUnavailable):
                        keep_previous(r, "serve unreadable")
                    continue
                for publish_port in publish_ports:
                    try:
                        ensure(publish_port, path, target, bool(g))
                    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                        result["errors"][r["id"] if publish_port == port else f"{r['id']}@{publish_port}"] = str(e)[:200]
                        unreadable = unreadable or (publish_port == port and isinstance(e, ServeUnavailable))
                if r["id"] in result["errors"]:
                    if unreadable:
                        keep_previous(r, "serve unreadable")
                    elif not hold_address(r, result["errors"][r["id"]]) and g:
                        no_wizard_path(r, path, result["errors"][r["id"]])
                    continue
            if implicit:
                # Also on the shell's origin, so Wizard (same-origin views only) opens it in a window. The app keeps
                # its own port too. A different route already on the shell's own port means the app keeps opening
                # at its own address, exactly as before; other shell aliases are best effort.
                itarget = f"http://127.0.0.1:{r['port']}" + ("" if implicit["strip"] else implicit["path"])
                if r["id"] in proofs:
                    # Owner-proof app (owner_proof.py): its Wizard path goes through the owner edge, which
                    # authenticates the owner and signs each request. Without a live edge socket it is NOT
                    # downgraded to its raw port (the app would refuse every owner request there): the previous
                    # address is kept and the reason is reported.
                    edge = owner_proof.edge_target(home, r["id"])
                    if edge is None or not implicit["strip"]:
                        result["errors"][r["id"]] = "owner edge not running; Wizard path left as it was"
                        keep_previous(r, "owner edge unavailable")   # else unpublished until the edge is up
                        continue
                    itarget = edge
                if apply:
                    wpath = implicit["path"]
                    try:
                        iports = gateway_shell_ports(serve_status(), ts["host"], int(shell_port))
                    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                        iports, implicit = [], None
                        result.setdefault("gateway_skipped", {})[r["id"]] = skipped = str(e)[:200]
                        unreadable = isinstance(e, ServeUnavailable)
                    for publish_port in iports:
                        try:
                            ensure(publish_port, implicit["path"], itarget, True)
                        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                            result.setdefault("gateway_skipped", {})[f"{r['id']}@{publish_port}"] = skipped = str(e)[:200]
                            if publish_port == int(shell_port):
                                implicit = None
                                unreadable = isinstance(e, ServeUnavailable)
                                break
                    if not implicit and not unreadable and hold_address(r, skipped):
                        continue
                    if not implicit and not unreadable and skipped:
                        no_wizard_path(r, wpath, skipped)
            if not implicit and unreadable and keep_previous(r, "serve unreadable"):
                continue
            if implicit:
                result["links"].append({**r, "url": f"https://{ts['host']}:{shell_port}{implicit['path']}",
                                        "open": implicit["path"], "gateway_strip": implicit["strip"],
                                        "gateway_implicit": True, "own": f"https://{ts['host']}:{r['port']}{r['path']}",
                                        **({"owner_proof": "edge"} if r["id"] in proofs else {})})
                continue
            url = f"https://{ts['host']}:{port}{g['path'] if g else r['path']}"
            result["links"].append({**r, "url": url, "open": g["path"] if g else url,
                                    **({"gateway_strip": g["strip"]} if g else {})})
        if shell_port:
            from . import resources
            try:
                result["resources"] = resources.publish(ts["host"], shell_port, api_port, apply)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                result["errors"]["resources"] = "Private resource route unavailable; existing routes left untouched"
            # The box's device registry (Resources > Devices, the Wizard switcher) beside it, under the same rules.
            try:
                result["devices"] = resources.publish(ts["host"], shell_port, api_port, apply, resources.DEVICES_PATH)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                result["errors"]["devices"] = "Private devices route unavailable; existing routes left untouched"
    if not apply:
        return {**result, "dry_run": True}
    if keep_unlisted:
        installed, listed = {a["id"] for a in reg.get("apps") or []}, {r["id"] for r in rows}
        result["links"] += [link for i, link in prev.items() if i in installed - listed]
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / "links.json.tmp"
    tmp.write_text(json.dumps(result, indent=2) + "\n")
    tmp.replace(home / "links.json")
    return result


def apply_to_registry(reg: dict, home: Path) -> dict:
    """Give each published app the address a browser can open (links.json) as its view url, which is what the
    Agent Service hands the shell. The box-only address stays in view.local for `wam links` and health checks."""
    try:
        saved = json.loads((home / "links.json").read_text())
    except (OSError, ValueError):
        return reg
    opens = {l["id"]: l.get("open") or l.get("url") for l in saved.get("links") or [] if l.get("id")}
    blocked = saved.get("not_in_wizard") or {}
    for a in reg.get("apps") or []:
        v = a.get("view")
        if v and opens.get(a["id"]):
            v.setdefault("local", v.get("url"))
            v["url"] = opens[a["id"]]
        if v:
            # #1683: no path on the Wizard's origin, so a Wizard window (frame-src: own origin) can't show this page.
            # The shell says why instead of framing an address it refuses.
            if blocked.get(a["id"]):
                v["frame_blocked"] = str(blocked[a["id"]])
            else:
                v.pop("frame_blocked", None)
    return reg


def doctor_row(home: Path) -> tuple[str, bool | None, str] | None:
    """wam doctor: apps whose page can't open inside a Wizard window, and why (#1683). None when every page can."""
    try:
        saved = json.loads((home / "links.json").read_text())
    except (OSError, ValueError):
        return None
    blocked = saved.get("not_in_wizard") or {}
    if not isinstance(blocked, dict) or not blocked:
        return None
    names = {l.get("id"): l.get("name") for l in saved.get("links") or [] if isinstance(l, dict)}
    apps = "; ".join(f"{names.get(i) or i}: {why}" for i, why in sorted(blocked.items()))
    return (DOCTOR_ROW, None, f"{apps}. Remove the other route (`tailscale serve status` shows it; "
                              f"`sudo tailscale serve --https=<port> --set-path=<path> off`), then run `wam links`.")


def describe(result: dict) -> str:
    if not result["links"]:
        return result.get("note") or "No app with a page is installed yet."
    lines = ["Open on any device signed in to your Tailscale:"]
    for l in result["links"]:
        lines.append(f"  {l['name']:<28} {l['url']}")
    for app_id, err in result["errors"].items():
        lines.append(f"  {app_id}: not published ({err})")
    return "\n".join(lines)
