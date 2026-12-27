"""The owner door for scheduled app checks (wizard-agent-service#1035, shell switch wizard/scheduled-app-checks).

The owner approves one read-only app action on a schedule in Settings > Schedules. On a stock box the Agent Service can't
tell the owner from a script beside the agent (every local caller is the owner there), so approval comes through here:
`_app-checks` on the Store listener, after `store_install.check_request` proved the owner's own device (the owner's
Tailscale login, not a program on this box, the shell's origin, `X-Wizard-Store: 1`). `GET _app-checks?op=list|actions`
only reads (the shell answers a repeated POST from its cache, so reads must be GET); it needs the owner's login from
another device too. The request goes to the Agent Service's `POST /wizard/v1/app-checks` with `X-Wizard-Owner-Door`, a
key only this host user and the Agent Service hold.

The key is `owner_door` in the Agent Service's own `grants/agent-service.json` (gateway_keys.path: 0600, its data
folder, mounted into no agent or app). It is made once, on the first request while the owner's switch is on; with the
switch off the Agent Service answers 404 and nothing is written. gateway_keys.sync keeps it. Never printed or returned.
"""
from __future__ import annotations

import json
import re
import secrets
import urllib.error
import urllib.request
from pathlib import Path

from . import gateway_keys

STORE_PATH = "_app-checks"            # under /wizard-os-home/store-install/ (StoreHandler)
SERVICE_PATH = "/wizard/v1/app-checks"
HEADER = "X-Wizard-Owner-Door"
FIELD = "owner_door"
KEY = re.compile(r"[0-9a-f]{64}")
READS = ("list", "actions")          # what a GET may ask; the rest is POST
MAX_BODY = 32 * 1024
TIMEOUT_S = 150                       # a preview is one real app call; the Agent Service gives it 120 s


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the key never follows a redirect
        return None


def _open(request, timeout: float):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(request, timeout=timeout)


def _post(origin: str, body: bytes, key: str, home, opener=_open) -> tuple[int, dict]:
    from . import browser_boundary
    r = urllib.request.Request(origin + SERVICE_PATH, data=body, method="POST", headers={
        "Accept": "application/json", "Content-Type": "application/json", **browser_boundary.owner_headers(home),
        **({HEADER: key} if key else {})})
    try:
        with opener(r, TIMEOUT_S) as resp:
            code, raw = resp.status, resp.read(1024 * 1024)
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read(64 * 1024)
    except (OSError, urllib.error.URLError):
        return 503, {"error": "service_unreachable", "message": "Wizard's Agent Service isn't answering"}
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        out = {}
    return code, out if isinstance(out, dict) else {}


def _files(home: Path, root: Path):
    """The Agent Service's key file and how to reach it, the same place gateway_keys.sync writes."""
    for app in gateway_keys.AGENT_SERVICE_APPS:
        os_home = root / "app-data" / gateway_keys.STORE / app / "data" / "wizard-os"
        files = gateway_keys.RuntipiFiles(root)
        if (root / "apps" / gateway_keys.STORE / app).is_dir():
            return os_home, files
    os_home = gateway_keys.host_gateway_home(home)
    if os_home is None:
        return None, None
    from .inbox_tokens import HostFiles
    return os_home, HostFiles()


def door_key(home: Path, root: Path, mint: bool = False, files=None) -> str:
    """The door key, or "" when there is none (or its file can't be used). `mint` makes it when missing, or puts the file's mode right."""
    os_home, reach = _files(home, root)
    if os_home is None:
        return ""
    reach = files or reach
    gw = os_home / "grants" / "agent-service.json"

    def read():
        raw = reach.read(gw)
        doc = json.loads(raw) if raw is not None else {}
        if not isinstance(doc, dict):
            raise ValueError("unexpected shape")
        key = doc.get(FIELD)
        return doc, key if isinstance(key, str) and KEY.fullmatch(key) else ""
    try:
        if not mint:
            return read()[1]
        with gateway_keys.locked(home):     # gateway_keys.sync rewrites the same file
            doc, key = read()
            st, had = reach.stat(os_home), reach.stat(gw)
            if st is None or (key and had == (0o600, st[1], had[2])):
                return key
            # No key yet, or the Agent Service ignores the file: Runtipi opens up the modes in an app's data folder
            # when it restarts the app, and the Service reads this file only as its own and 0600.
            key = key or secrets.token_hex(32)
            reach.write(gw, gateway_keys._dump({"outgoing": {}, **doc, FIELD: key}), 0o600, st[1], st[2])
            return key
    except (OSError, ValueError, RuntimeError):
        return ""


def forward(c, body: bytes, origin: str | None = None, post=_post, files=None) -> tuple[int, dict]:
    """One request of the authenticated owner. The caller (StoreHandler) already ran the owner gate."""
    from . import feature_switches as fs
    if not 0 < len(body) <= MAX_BODY:
        return 400, {"error": "invalid body size"}
    home, root = Path(c.home), Path(c.runtipi_root)
    origin = origin or fs.service_origin(home)
    if not origin:
        return 503, {"error": "service_unreachable", "message": "Wizard's Agent Service isn't answering"}
    code, out = post(origin, body, door_key(home, root, files=files), home)
    if code == 403 and out.get("error") == "owner_door_required":
        # No key yet, or one the Service can't use: only a Service with the owner's switch on answers this (404 off).
        key = door_key(home, root, mint=True, files=files)
        if not key:
            return 503, {"error": "no_owner_door", "message": "App checks can't be approved on this Wizard yet"}
        code, out = post(origin, body, key, home)
    return code, out
