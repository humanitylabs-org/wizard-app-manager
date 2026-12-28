"""Feature switches for one box: the WizardOS Tracker app's 'Try it' and Settings' "Try new features" (Miguel, 7 Nov 2026).

Feature switches live in Settings › Appearance ("Try new features", For testers only) and in the WizardOS Tracker
app, one shared state. Only on the For testers channel (`latest`): on For everyone (`stable`) every switch stays off
and none can be turned on (the shell enforces the same: wizard-ux core/experience.js). Owner settings are the exception
(James, 9 Dec 2026, wizard-ux#2665): a switch whose shell manifest names `setting: "<Settings page>"` is a lasting owner
choice shown on that Settings page, not an experiment, so it reads, lists and flips the same on both channels.

Where the state lives (unchanged; this module adds no second copy):
  the owner's Files, Pages/wizard-look/look.json, read and written through the Agent Service Pages file API on the
  box's loopback (`GET/PUT /wizard/v1/pages/wizard-look/look.json`: versioned, a stale save is 409 with the newer text,
  every save kept in Pages history). Its `tweaks` map is `{"<author>/<id>": {"on": bool, "at": n}}`; every shell
  merges per choice, newest `at` wins (wizard-ux core/look-sync.js), and repaints within ~30 s. A switch set here is
  written with `at` = the file's highest revision + 1, so it wins over every earlier device choice.
Which switches exist: the running shell's own catalog (`<wizard-ux>/wizard-os-home/tweaks/catalog.json` and each
  `<id>/manifest.json`), minus built-in features (catalog `defaults`) and shell views (manifest `view`), which are not
  feature switches.

Who may call (the owner, nothing else; no app key, no container networking, nothing to install):
  - in a browser: the Tracker's page runs inside the owner's Wizard on the shell's origin
    (`https://<box>:8444/wizard-os-tracker/`), so it calls the same owner-only, same-origin route Settings › Updates
    already uses: `/wizard-os-home/store-install/_feature-switches`, which Tailscale Serve proxies to the wam store
    listener (`StoreHandler`, :7791) with the owner's Tailscale identity. POST needs the shell's Origin,
    `X-Wizard-Store: 1` and JSON (store_install.check_request), like every other owner change there.
  - on the server: `wam feature-switches [--on ID|--off ID]`, or `Authorization: Bearer <~/.wizard-os/api-token>` on
    `wam serve` (127.0.0.1:7790) `/api/feature-switches`.

Both HTTP routes: GET -> listing(); POST {"id": "<author>/<id>", "on": true|false} -> set_switch().
401/403 without the owner, 409 on For everyone.

One catalog for core AND apps (Miguel, 10 Nov 2026): listing() also carries the switches of every installed app that
implements wizard.app-switches/1 (app_switches.py; ids `<app id>:<switch id>`, `kind: "app"`, each with the `issues`
it delivers), and set_switch() flips those in the app, server-side with the owner's proof. Core rows say `kind: "core"`
and carry `issues` from their manifest when it names them. Every row carries `reason` (DECISIONS #119:
experimental | preference | personal-data, app_switches.REASONS), None when its manifest or app states none. `apps` lists each switch-declaring app and whether it
answered.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import app_switches, browser_boundary

STORE_PATH = "_feature-switches"     # under /wizard-os-home/store-install/ (StoreHandler)
ID = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*")
ISSUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}#\d{1,7}")
SETTING = re.compile(r"[a-z][a-z0-9-]{0,31}")   # manifest `setting`: same rule as ux core/experience.js settingOf
LOOK = "/wizard/v1/pages/wizard-look/look.json"
# A box whose Agent Service is not a Runtipi app (a systemd service beside Hermes, behind the private gateway; #726)
# has no apps.json row for it or for the shell it serves. Then: WIZARD_AGENT_SERVICE_ORIGIN, else the Agent Service's
# default loopback port when it answers like one. Its shell is the same process (`/wizard-os-home/...`).
SERVICE_ORIGIN_ENV = "WIZARD_AGENT_SERVICE_ORIGIN"
DEFAULT_SERVICE_PORT = 8923
LOOPBACK = re.compile(r"http://127\.0\.0\.1:\d{1,5}")
# With an owner proof configured, the Agent Service treats a loopback caller without it as anonymous (403
# owner_required on Pages). wam sends the same secret the trusted front proxy sends, read per call, never cached:
# WIZARD_OWNER_PROOF_FILE in wam's own environment, else <wizard home>/owner-proof/agent-service-proof, else the
# WIZARD_OWNER_PROOF_FILE of the Agent Service process itself when it runs as this user.
OWNER_PROOF_HEADER = "X-Wizard-Owner-Proof"
OWNER_PROOF_ENV = "WIZARD_OWNER_PROOF_FILE"
OWNER_PROOF_FILE = "owner-proof/agent-service-proof"


class SwitchError(RuntimeError):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


def _home(home: Path | None) -> Path:
    from .updates import _home as h
    return h(home)


# --- what exists and what is on ----------------------------------------------------------------------------------

def shell_origin(home: Path | None = None) -> str | None:
    """Loopback origin of this box's Wizard UX shell (its registry health URL). A box without a wizard-ux row
    serves the shell from the Agent Service process itself (#726), so that origin is used instead."""
    try:
        for a in json.loads((_home(home) / "apps.json").read_text()).get("apps") or []:
            health = str(a.get("health") or "")
            if a.get("id") == "wizard-ux" and health.startswith("http://127.0.0.1:"):
                return health.rsplit("/", 1)[0]
    except (OSError, ValueError, AttributeError):
        pass
    return service_origin(home)


_probe_cache: dict = {}


def _looks_like_service(origin: str, timeout: float = 2) -> bool:
    """Whether an Agent Service answers on this loopback origin (its /wizard/health shape), cached for a minute."""
    hit = _probe_cache.get(origin)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    try:
        with urllib.request.urlopen(f"{origin}/wizard/health", timeout=timeout) as r:  # noqa: S310 - loopback
            j = json.loads(r.read(65536) or b"{}")
        ok = isinstance(j, dict) and j.get("status") == "ok" and "upstream_reachable" in j
    except (OSError, ValueError, urllib.error.URLError):
        ok = False
    _probe_cache[origin] = (time.monotonic(), ok)
    return ok


def service_origin(home: Path | None = None, timeout: float = 2) -> str | None:
    """Loopback origin of this box's Agent Service: alongside.json / apps.json (updates.service_origin), else
    WIZARD_AGENT_SERVICE_ORIGIN, else its default port 127.0.0.1:8923 when a process of this user listens there and
    answers like an Agent Service (#726, #797). `timeout`: seconds for that health probe."""
    from .updates import service_origin as registered
    got = registered(home)
    if got:
        return got
    env = (os.environ.get(SERVICE_ORIGIN_ENV) or "").strip().rstrip("/")
    if LOOPBACK.fullmatch(env):
        return env
    # The default port is only trusted when THIS user's process listens on it (checked every call, never cached):
    # an answer on /wizard/health proves nothing, and wam sends the owner's look.json and owner proof there (#798).
    default = f"http://127.0.0.1:{DEFAULT_SERVICE_PORT}"
    return default if _own_listener(DEFAULT_SERVICE_PORT) and _looks_like_service(default, timeout) else None


def _read_secret(path, private: bool) -> str:
    """A >= 32-character secret from a regular file (never a symlink). `private`: also our own file, 0600."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except (OSError, TypeError, ValueError):
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            return ""
        if private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
            return ""
        value = os.read(fd, 4097).decode("utf-8").strip()
    except (OSError, UnicodeError):
        return ""
    finally:
        os.close(fd)
    return value if 32 <= len(value) <= 4096 else ""


def _euid() -> int:
    return os.geteuid()


def _own_listen_sockets(port: int) -> set[str]:
    """`socket:[inode]` names of the listening TCP sockets on `port` that belong to this user."""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for r in rows:
            p = r.split()
            try:
                if len(p) > 9 and p[3] == "0A" and int(p[1].rsplit(":", 1)[1], 16) == port and int(p[7]) == _euid():
                    inodes.add(f"socket:[{p[9]}]")
            except ValueError:
                continue
    return inodes


def _own_listener(port: int) -> bool:
    """Whether a process of this user (not another user, not an app's published port) listens on loopback `port`."""
    return bool(_own_listen_sockets(port))


def _listener_proof_file(port: int) -> str | None:
    """WIZARD_OWNER_PROOF_FILE of the process listening on loopback `port`, only when it runs as this user (its
    /proc environment is readable by us alone then; another user's process is never looked at)."""
    inodes = _own_listen_sockets(port)
    if not inodes:
        return None
    for pid in (d for d in os.listdir("/proc") if d.isdigit()):
        try:
            if os.stat(f"/proc/{pid}").st_uid != _euid():
                continue
            fds = os.listdir(f"/proc/{pid}/fd")
            if not any(os.readlink(f"/proc/{pid}/fd/{fd}") in inodes for fd in fds):
                continue
            env = open(f"/proc/{pid}/environ", "rb").read(1 << 20).split(b"\0")
        except OSError:
            continue
        for kv in env:
            k, _, v = kv.partition(b"=")
            if k == OWNER_PROOF_ENV.encode() and v:
                return v.decode("utf-8", "replace")
        return None
    return None


def owner_proof(home: Path | None, origin: str | None) -> str:
    """The Agent Service owner proof for a loopback call to `origin`, '' when this box has none (then the Service
    is not strict and needs none). Read on every call; never logged or returned to a client."""
    if not origin or not LOOPBACK.fullmatch(origin):
        return ""
    env = os.environ.get(OWNER_PROOF_ENV)
    if env:
        got = _read_secret(env, private=False)
        if got:
            return got
    got = _read_secret(_home(home) / OWNER_PROOF_FILE, private=True)
    if got:
        return got
    try:
        path = _listener_proof_file(int(origin.rsplit(":", 1)[1]))
    except (OSError, ValueError):
        path = None
    return _read_secret(path, private=False) if path else ""


def _get(url: str, timeout: float = 8):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                timeout=timeout) as r:
        return json.loads(r.read())


def _setting(m) -> str:
    """The Settings page an owner setting's manifest names, or "" for a feature switch (wizard-ux#2665)."""
    p = m.get("setting") if isinstance(m, dict) else None
    return p if isinstance(p, str) and SETTING.fullmatch(p) else ""


def owner_setting(tid: str, home: Path | None = None, fetch=_get) -> bool:
    """Whether the running shell's manifest makes `tid` an owner setting (works on For everyone too). Reads just that
    one manifest; False when the shell or the manifest can't be read."""
    origin = shell_origin(home) if isinstance(tid, str) and ID.fullmatch(tid) else None
    if not origin:
        return False
    try:
        return bool(_setting(fetch(f"{origin}/wizard-os-home/tweaks/{tid}/manifest.json")))
    except (OSError, ValueError, urllib.error.URLError):
        return False


def catalog(home: Path | None = None, fetch=_get) -> list[dict]:
    """The feature switches the running shell ships: catalog tweaks minus built-ins and views."""
    origin = shell_origin(home)
    if not origin:
        raise SwitchError("can't find this Wizard's shell (no wizard-ux in apps.json and no Agent Service)", 503)
    base = f"{origin}/wizard-os-home/tweaks"
    try:
        cat = fetch(f"{base}/catalog.json")
    except (OSError, ValueError, urllib.error.URLError) as e:
        raise SwitchError(f"can't read the shell's feature list ({str(e)[:120]})", 503) from None
    builtin = set(cat.get("defaults") or [])
    out = []
    for tid in cat.get("tweaks") or []:
        if not isinstance(tid, str) or not ID.fullmatch(tid) or tid in builtin:
            continue
        try:
            m = fetch(f"{base}/{tid}/manifest.json")
        except (OSError, ValueError, urllib.error.URLError):
            m = {}
        if not isinstance(m, dict) or m.get("view"):
            continue                                   # a shell view is a way to see the shell, chosen in Settings
        issues = [str(i) for i in (m.get("issues") or []) if isinstance(i, str) and ISSUE.fullmatch(i)][:12]
        # filed_by: who filed the switch's issue (wizard-ux#2141): a builder-shipped switch sits under wizard/ whoever
        # asked for it, so this, not the id prefix, is the person Settings and the Tracker name ("by Miguel").
        filed_by = m.get("filed_by").strip()[:60] if isinstance(m.get("filed_by"), str) else ""
        out.append({"id": tid, "name": str(m.get("name") or tid)[:120], "description": str(m.get("description") or "")[:600],
                    "author": tid.split("/")[0], "filed_by": filed_by, "kind": "core", "issues": issues,
                    "setting": _setting(m), "reason": app_switches.reason(m.get("reason"))})
    return sorted(out, key=lambda t: (t["name"].lower(), t["id"]))


class Pages:
    """look.json through the Agent Service Pages file API on loopback (the shell's own path, the same history)."""

    def __init__(self, origin: str | None, timeout: float = 10, proof=None):
        if not origin:
            raise SwitchError("can't reach the Agent Service (Pages)", 503)
        self.origin = origin
        self.timeout = timeout
        self.proof = proof or (lambda: "")      # owner proof, read per request (#726, #797)

    def _req(self, method: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        proof = self.proof()
        r = urllib.request.Request(self.origin + LOOK, data=data, method=method,
                                   headers={"Accept": "application/json", **browser_boundary.owner_headers(),
                                            **({OWNER_PROOF_HEADER: proof} if proof else {}),
                                            **({"Content-Type": "application/json"} if data else {})})
        try:
            with urllib.request.urlopen(r, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}
        except (OSError, urllib.error.URLError) as e:
            raise SwitchError(f"can't reach the Agent Service ({str(e)[:120]})", 503) from None

    def get(self) -> tuple[dict, str | None]:
        code, j = self._req("GET")
        if code == 200 and isinstance(j.get("text"), str):
            try:
                doc = json.loads(j["text"])
            except ValueError:
                doc = None
            # Unreadable or another schema version: hand back an UNREADABLE marker so set_switch refuses to write
            # over it (the owner's skin, views and backdrop live in this file); listing reads it as "nothing on".
            return (doc if _readable(doc) else UNREADABLE), j.get("version")
        if code == 404 and j.get("error") == "file_not_found":
            return {"version": 1}, None
        raise SwitchError(f"can't read look.json (HTTP {code})", 503)

    def put(self, doc: dict, version: str | None) -> tuple[bool, dict | None, str | None]:
        code, j = self._req("PUT", {"text": json.dumps(doc, indent=1) + "\n", "version": version})
        if 200 <= code < 300:
            return True, None, j.get("version")
        cur = j.get("current") if isinstance(j, dict) else None
        if code == 409 and isinstance(cur, dict):
            try:
                newer = json.loads(cur.get("text") or "{}") if cur.get("exists") else {"version": 1}
            except ValueError:
                newer = None
            return False, (newer if _readable(newer) else UNREADABLE), cur.get("version")
        raise SwitchError(f"can't save look.json (HTTP {code})", 503)


UNREADABLE = {"version": None, "unreadable": True}   # look.json exists but is not a version-1 document we understand


def _readable(doc) -> bool:
    return isinstance(doc, dict) and doc.get("version") == 1


def _refuse_unreadable(doc) -> None:
    if not _readable(doc):
        raise SwitchError("look.json is unreadable or from a newer WizardOS, so it was left alone; "
                          "fix or update it first", 409)


def _pages(home: Path | None, timeout: float = 10) -> Pages:
    """Finding the Service and the Pages request share one `timeout` budget (a hot-path caller passes 2 s)."""
    start = time.monotonic()
    origin = service_origin(home, min(2.0, timeout))
    left = max(0.2, timeout - (time.monotonic() - start))
    return Pages(origin, left, proof=lambda: owner_proof(home, origin))


def _tweaks(doc: dict) -> dict:
    t = doc.get("tweaks")
    return {k: v for k, v in (t.items() if isinstance(t, dict) else []) if ID.fullmatch(k) and isinstance(v, dict)
            and isinstance(v.get("on"), bool)}


def _revision(doc: dict) -> int:
    ats = [doc.get("skin", {}).get("at") if isinstance(doc.get("skin"), dict) else 0]
    for k in ("tweaks", "defaults", "views"):
        if isinstance(doc.get(k), dict):
            ats += [v.get("at") for v in doc[k].values() if isinstance(v, dict)]
    if isinstance(doc.get("desktopBackdrop"), dict):
        ats.append(doc["desktopBackdrop"].get("at"))
    return max([int(a) for a in ats if isinstance(a, (int, float)) and a >= 0] or [0])


def _channel(home: Path | None) -> str:
    from .updates import channel
    return channel(home)


def _app_rows(home, app_rows):
    if app_rows is not None:
        return app_rows
    try:
        return app_switches.listing(home)
    except Exception as e:                      # noqa: BLE001 - an app never takes the core catalog down
        return [], [{"id": "", "ok": False, "error": f"app switches: {str(e)[:120]}"}]


def listing(home: Path | None = None, fetch=_get, pages: Pages | None = None, app_rows=None, gh=None) -> dict:
    """Every feature switch with whether it is on for this box. On For everyone all core ones are off and locked;
    app switches (`kind: "app"`) follow the app's own state."""
    chan = _channel(home)
    locked = chan != "latest"
    doc, _ = (pages or _pages(home)).get()
    saved = _tweaks(doc) if _readable(doc) else {}
    cat = catalog(home, fetch)
    # GitHub is asked only for the real shell (or a test's own gh fake), never for a test's fake shell.
    gone = set(withdrawn_ids(cat, gh=gh)) if (gh or fetch is _get) else set()
    rows = [{**t, "on": not (locked and not t["setting"]) and saved.get(t["id"], {}).get("on") is True,
             "locked": locked and not t["setting"]} for t in cat]   # owner settings never lock
    # A withdrawn switch leaves the list at once; one that is still on stays so its owner can turn it off.
    rows = [r for r in rows if r["id"] not in gone or r["on"]]
    apps, status = _app_rows(home, app_rows)
    return {"channel": chan, "channel_name": "For testers" if chan == "latest" else "For everyone", "locked": locked,
            "note": ("Feature switches are for testers: choose For testers in Settings › About & updates."
                     if locked else ""), "switches": rows + list(apps), "apps": list(status),
            # What this App Manager can do, so the shell only offers what the box supports (#997: the Install
            # sheet for an app the agent built)
            "install_agent_builds": True, "withdrawn": sorted(gone)}


def withdrawn_ids(rows=None, home: Path | None = None, fetch=_get, gh=None) -> list[str]:
    """Core switches whose item was withdrawn or dropped (wam/withdrawn_switches.py); [] when GitHub can't say."""
    from . import withdrawn_switches
    try:
        return withdrawn_switches.withdrawn(catalog(home, fetch) if rows is None else rows, gh)
    except SwitchError:
        return []


def state(tid: str, home: Path | None = None, pages: Pages | None = None, timeout: float = 10) -> bool | None:
    """Whether the owner turned feature switch `tid` on; None when that can't be read right now (the Agent Service is
    restarting), for code that must not take a failed read for "off". Always False on For everyone (except an owner
    setting: wizard-ux#2665)."""
    try:
        if not ID.fullmatch(tid):
            return False
        if _channel(home) != "latest" and not owner_setting(tid, home, lambda u: _get(u, min(timeout, 8))):
            return False
        doc, _ = (pages or _pages(home, timeout)).get()
        return _tweaks(doc).get(tid, {}).get("on") is True if _readable(doc) else None
    except (SwitchError, OSError, ValueError):
        return None


def is_on(tid: str, home: Path | None = None, pages: Pages | None = None, timeout: float = 10) -> bool:
    """`state()` for box-side code gated on a switch (#400), where a failed read counts as off. Reads the same
    look.json `tweaks` map as listing(). `timeout`: seconds for the Pages read; a caller on a hot path
    (updates.status) passes a short one."""
    return state(tid, home, pages, timeout) is True


def set_switch(tid: str, on: bool, home: Path | None = None, fetch=_get, pages: Pages | None = None,
               by: str = "owner", origin: str | None = None) -> dict:
    """Turn one feature switch on or off for this box (every device of the owner follows within ~30 s).
    `<app id>:<switch id>` flips that app's own switch in the app, as the owner."""
    if isinstance(tid, str) and ":" in tid:
        try:
            row = app_switches.set_switch(tid, on, home, origin=origin)
        except app_switches.AppSwitchError as e:
            raise SwitchError(str(e), e.code) from None
        try:
            out = listing(home, fetch, pages)
        except SwitchError:                     # the app flipped; the core half can't be read right now
            apps, status = _app_rows(home, None)
            out = {"switches": list(apps), "apps": list(status)}
        return {**out, "changed": {"id": tid, "on": row["on"], "by": by}}
    if not isinstance(tid, str) or not ID.fullmatch(tid):
        raise SwitchError("send {\"id\": \"<author>/<id>\", \"on\": true|false}")
    if not isinstance(on, bool):
        raise SwitchError("\"on\" must be true or false")
    rows = {t["id"]: t for t in catalog(home, fetch)}
    if _channel(home) != "latest" and not rows.get(tid, {}).get("setting"):    # owner settings work on both channels
        raise SwitchError("Feature switches are for testers: this Wizard is on For everyone, so they stay off", 409)
    if tid not in rows:
        raise SwitchError(f"{tid} is not a feature switch on this Wizard", 404)
    p = pages or _pages(home)
    doc, version = p.get()
    for _ in range(4):                                  # a device saved meanwhile: merge onto its newer text, retry
        _refuse_unreadable(doc)                         # never overwrite the owner's skin/views with an empty file
        doc = {**doc, "version": 1}
        doc["tweaks"] = {**_tweaks(doc), tid: {"on": on, "at": _revision(doc) + 1}}
        ok, newer, version = p.put(doc, version)
        if ok:
            out = listing(home, fetch, p)
            return {**out, "changed": {"id": tid, "on": on, "by": by}}
        doc = newer or {"version": 1}
    raise SwitchError("look.json kept changing; try again", 409)
