"""The owner's phones, for Settings > Devices (wizard-agent-service#1055).

On a standard install Tailscale runs on this host, where the Agent Service's container can't ask it, so the page said
"No phone paired yet" to a phone that was using it. The `wam serve` watch looks once a minute and leaves the phones in
`tailnet-phones.json`, in the Wizard home and in the Agent Service's own home, readable by nobody else. The Service
shows them only while the file is fresh (server/phone-setup.mjs), so a stopped App Manager or a restored backup never
passes off an old list as the current one.

Which devices and which names: the same rules as the Service's own helper (wizard-agent-service
ops/private-access/wizard-private-access, owner_peers). Only the account this box is signed in with; a device shared
in from another account never counts. The name is the MagicDNS label, because iOS calls itself "localhost".
"""
from __future__ import annotations

import datetime as _dt
import json
import subprocess
import threading
import time
from pathlib import Path

from .owner_devices import PHONE_OS

FILE = "tailnet-phones.json"
SCHEMA = "wizard.tailnet-phones/1"
WATCH_EVERY_S = 60.0
REWRITE_S = 300.0      # an unchanged list is written again this often: the Service stops trusting it after 30 minutes
MAX_PHONES = 32

_given: dict[Path, tuple[list, float]] = {}   # Wizard home -> what was last saved there, and when


def owner_phones(status: dict) -> list[dict]:
    """The phones and tablets on the owner's account in a `tailscale status --json` answer, online first."""
    owner = (status.get("Self") or {}).get("UserID")
    if status.get("BackendState") != "Running" or owner is None:
        return []
    phones = []
    for peer in (status.get("Peer") or {}).values():
        if not isinstance(peer, dict) or peer.get("UserID") != owner or str(peer.get("OS")).lower() not in PHONE_OS:
            continue
        host, seen = str(peer.get("HostName") or ""), str(peer.get("LastSeen") or "")
        name = str(peer.get("DNSName") or "").split(".")[0] or (host if host.lower() != "localhost" else "") or "phone"
        online = peer.get("Online") is True
        phones.append({"name": name[:64], "os": str(peer["OS"])[:32], "online": online,
                       "last_seen": None if online or not seen or seen.startswith("0001-") else seen})
    return sorted(phones, key=lambda p: (not p["online"], p["name"]))[:MAX_PHONES]


def _status() -> dict | None:
    """Tailscale's own answer; None when it isn't installed or could not be read, which says nothing about phones."""
    from . import links
    try:
        doc = json.loads(links._run(["tailscale", "status", "--json"]).stdout or "null")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("BackendState") else None


def share(c, now: float | None = None) -> bool:
    """Save the list when it changed or is due again. False when nothing was written."""
    from . import disk_space, gateway_keys, restore_lock
    now, home = time.time() if now is None else now, Path(c.home)
    status = _status()
    if status is None:
        return False
    phones = owner_phones(status)
    before, at = _given.get(home, (None, 0.0))
    if phones == before and 0 <= now - at < REWRITE_S:
        return False
    with restore_lock.no_restore(getattr(c, "runtipi_root", None), wait=False) as free:
        if not free:   # a backup import is putting the Service's files back: next time
            return False
        stamp = _dt.datetime.fromtimestamp(now, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        doc = {"schema": SCHEMA, "checked_at": stamp, "phones": phones}
        disk_space._write(home / FILE, doc)
        gateway_keys.give_service(c, FILE, doc)
    _given[home] = (phones, now)
    return True


def start_watch(c, every: float = WATCH_EVERY_S, first: float = 15.0) -> None:
    def loop():
        time.sleep(first)
        while True:
            try:
                share(c)
            except Exception as e:  # noqa: BLE001 - keep watching
                print(f"note: the owner's phones were not saved ({str(e)[:160]})", flush=True)
            time.sleep(every)
    threading.Thread(target=loop, name="tailnet-phones-watch", daemon=True).start()
