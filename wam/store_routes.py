"""Store/Updates Serve routes follow the tailnet, not only installs (WAM#1392).

The Store/Updates listener (:7791) accepts a change only from an origin whose Serve site carries the
`/wizard-os-home/store-install` handler (store_install.served_origins). Those routes are made by `store_data_cmd()`,
which runs when the shell is installed, on a quick update, or by hand. A box installed before its first Tailscale sign-in
(every Mac: setup first, sign-in later in Settings > Phones & devices) got "Tailscale isn't connected yet" then, and
nothing ran it again, so every Settings change answered "wrong origin" until the shell was reinstalled.

`heal(c)` publishes them as soon as Tailscale is Running: from the `wam serve` watch (every few minutes) and from the
listener when it refuses a change as "wrong origin" (then it re-reads the origins). It only reruns the idempotent
`store_data_cmd` (adds missing routes, never replaces a different handler), single-flight, at most once a minute.
"""
from __future__ import annotations

import json
import threading
import time

MIN_GAP_S = 60.0       # at most one attempt a minute, whoever asks
WATCH_EVERY_S = 300.0  # the `wam serve` watch

_lock = threading.Lock()
_last: dict[str, float | None] = {"at": None}


def saved_host(c) -> str:
    """links.json's host ('' when there is none yet)."""
    try:
        return str(json.loads((c.home / "links.json").read_text()).get("host") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def host(c) -> str:
    """This box's tailnet name: links.json's host, else Tailscale's own (links.json may not exist yet after a
    sign-in that came after setup). '' when Tailscale isn't Running."""
    h = saved_host(c)
    if h:
        return h
    from . import links
    ts = links.tailnet()
    return ts["host"] if ts.get("state") == "Running" else ""


def shell_port(c) -> int:
    """The shell's loopback port: alongside.json on alongside boxes, else the saved apps.json (no Runtipi call)."""
    from . import alongside, store_data
    al = alongside.load(c.home)
    if al:
        return int((al.get("shell") or {}).get("port") or 0)
    try:
        reg = json.loads((c.home / "apps.json").read_text())
    except (OSError, ValueError):
        return 0
    return store_data.fresh_ports(reg)[0] if isinstance(reg, dict) else 0


def missing(c) -> bool:
    """True when Tailscale is Running and any owner shell port (the shell's own plus aliases) lacks one of the Store
    routes (Store data or Store Get). A different handler already on a path is not "missing": it is never replaced,
    so retrying it would change nothing."""
    from . import links, store_data
    ts = links.tailnet()
    if ts.get("state") != "Running" or not ts.get("host"):
        return False
    port = shell_port(c)
    if not port:
        return False
    try:
        cfg = links.serve_status()
    except ValueError:   # Serve unreadable this time: says nothing about the routes
        return False
    return any(links.route_status(cfg, ts["host"], p, path, target) == "missing"
               for p in links.gateway_shell_ports(cfg, ts["host"], port)
               for path, target, _ in store_data.wanted_routes())


def heal(c, now: float | None = None, log=None) -> dict | None:
    """Publish the Store routes when any is missing and Tailscale is Running. None when nothing was tried (routes
    there, signed out, another attempt running, or one was made less than MIN_GAP_S ago); else store_data_cmd's result."""
    now = time.monotonic() if now is None else now
    if not _lock.acquire(blocking=False):
        return None
    try:
        if _last["at"] is not None and now - _last["at"] < MIN_GAP_S:
            return None
        if not missing(c):
            return None
        _last["at"] = now
        from .cli import store_data_cmd
        try:
            out = store_data_cmd(c)
        except Exception as e:  # noqa: BLE001 - never take the listener or the watch down for it
            out = {"state": "error", "error": str(e)[:200]}
        if log:
            log(f"store routes: published after a later Tailscale sign-in: {json.dumps(out)[:300]}")
        return out
    finally:
        _lock.release()


def start_watch(c, every: float = WATCH_EVERY_S, first: float = 30.0) -> None:
    def loop():
        time.sleep(first)
        while True:
            try:
                heal(c, log=lambda m: print(m, flush=True))
            except Exception:  # noqa: BLE001 - keep watching
                pass
            time.sleep(every)
    threading.Thread(target=loop, name="store-routes-watch", daemon=True).start()
