"""Where app pages and the App Store open on this box (wizard-app-manager#1278).

Every app page and the Store's data and Get routes reach the Wizard origin only through the box's OWN Tailscale Serve
(`wam links`, `wam store-data`). Without it the Agent Service serves app pages only to the box's own loopback address
(wizard-agent-service local-app-routes: never to a request that arrives with Tailscale identity headers from another
machine), and nothing routes the Store. So a box with no Tailscale of its own, opened through another machine's Serve
(settings.json `network.base_url` naming that machine), opens the shell and nothing else: apps answer 403, the Store
404. That layout is refused plainly here instead of supported: `wam doctor` (which the installer runs) says so.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

ROW = "Apps and the App Store open at this Wizard's address"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _addresses(home: Path) -> list[str]:
    """settings.json network.base_url and aliases, as written (any scheme)."""
    try:
        net = json.loads((Path(home) / "settings.json").read_text()).get("network") or {}
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(net, dict):
        return []
    aliases: list = net.get("aliases") if isinstance(net.get("aliases"), list) else []  # type: ignore[assignment]
    return [u.strip().rstrip("/") for u in [net.get("base_url"), *aliases] if isinstance(u, str) and u.strip()]


def _host(url: str) -> str:
    try:
        return (urlsplit(url if "://" in url else f"//{url}").hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def foreign_addresses(home: Path, own_host: str = "") -> list[str]:
    """Owner-set Wizard addresses that name neither this box's loopback nor its own Tailscale name."""
    own = own_host.lower().rstrip(".")
    return [u for u in _addresses(home) if (h := _host(u)) and h not in _LOOPBACK and h != own]


def _known_host(home: Path) -> str:
    try:
        return str(json.loads((Path(home) / "links.json").read_text()).get("host") or "").lower().rstrip(".")
    except (OSError, ValueError, AttributeError):
        return ""


def doctor_row(home: Path, tailnet=None, gateway=None) -> tuple[str, bool | None, str] | None:
    """None when the box's own Tailscale is up (apps and Store are routed there), when Tailscale can't be read, or on
    a box behind a company gateway (its own proof-checked Store path). Otherwise a FAIL when the owner opens the
    Wizard through another machine's address, else a warning that only the shell and loopback app pages work."""
    if gateway is None:
        try:
            from . import store_install
            gateway = bool(store_install.gateway_proof(home))
        except Exception:  # noqa: BLE001 - no readable gateway proof: not a gateway box
            gateway = False
    if gateway:
        return None
    if tailnet is None:
        from . import links
        tailnet = links.tailnet
    ts = tailnet()
    state, host = str(ts.get("state") or "unknown"), str(ts.get("host") or "")
    if state == "unknown" or (state == "Running" and host):
        return None
    why = "Tailscale is not installed" if state == "missing" else f"Tailscale is {state}"
    fix = ("Sign the box itself in to Tailscale (`sudo tailscale up`, open the sign-in link with your own account), "
           "then run `wam links` and `wam store-data`, and open the box's own address.")
    # Logged out or stopped, Tailscale reports no name: the box's own last published name (links.json) still counts as
    # its own, so a paired box that dropped off is told to sign in again, never that its address is another machine.
    far = [u for u in foreign_addresses(home, host) if not (known := _known_host(home)) or _host(u) != known]
    if far:
        return (ROW, False,
                f"this box has no Tailscale of its own ({why}), and settings.json network.base_url/aliases name an "
                f"address it does not serve itself ({', '.join(far[:3])}). Opened through another machine's Tailscale "
                f"Serve, that shows the Wizard shell only: every app page answers 403 and the App Store can't load; "
                f"this layout is not supported. {fix}")
    return (ROW, None,
            f"this box is not on Tailscale yet ({why}): app pages open only on the box's own loopback address "
            f"(over SSH: `wizard contact`) and the App Store needs the box's own Tailscale. {fix}")


def plain_note() -> str:
    """The `wam links` note on a box that is not on Tailscale yet."""
    return ("Tailscale isn't connected yet, so nothing is on your private network. Until it is, app pages open only on "
            "the box's own loopback address (over SSH: `wizard contact`) and the App Store can't load; opening the Wizard "
            "through another machine's Tailscale address shows the shell only. Run `sudo tailscale up`, open the "
            "sign-in link with YOUR Tailscale account, then `wam links` and `wam store-data`.")

