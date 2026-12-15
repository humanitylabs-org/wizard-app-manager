"""Restart notice (humanitylabs-org/wizard-os#1650): tell open apps a restart is coming, why and for how long.

Before a planned restart the App Manager posts a notice to the Agent Service (owner-only
`POST /wizard/v1/restart-notice`, wizard-agent-service docs/restart-notice.md); the shell keeps it while the box
is gone and says "Oscar is restarting · System update · usually back in about 2 min" instead of "Reconnecting…"
(switch wizard/restart-notice in wizard-ux). Who posts it:

- `hermes_update` around the Hermes gateway restart (cleared once Hermes answers again);
- `quiet_restart` right before the planned reboot it asks the root helper for;
- a user systemd unit (`wizard-restart-notice.service`) whose stop step runs while the computer shuts down, so any
  reboot or shutdown says so first ("System update" when the OS asked for a reboot, else "System restart").

Every call is best effort: a box without the route (an older Agent Service: 404) or with the service already gone
just carries on, and a notice nobody clears lapses on the service by itself.

    wam restart-notice announce [--what system|hermes|agent-service|wizardos|app] [--reason TEXT] [--expect SECONDS]
    wam restart-notice clear
    wam restart-notice shutdown      (the unit's stop step)
    wam restart-notice hook          (install or refresh the unit; the nightly run does this too)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

ROUTE = "/wizard/v1/restart-notice"
WHAT = ("system", "hermes", "agent-service", "wizardos", "app")
UNIT = "wizard-restart-notice.service"
REBOOT_FLAG = Path("/run/reboot-required")
# The Agent Service's change feed checks every 2 s; an open app then reads /wizard/health. Wait that long before
# letting the shutdown go on, so the notice reaches it before the box is gone.
SHUTDOWN_GRACE_S = 4


def _origin(home: Path | None) -> str | None:
    from .updates import service_origin
    return service_origin(home)


def _http(method: str, url: str, body: dict | None = None, timeout: float = 4) -> tuple[int, dict]:
    from .graceful_restart import http
    return http(method, url, body, timeout=timeout)


def announce(what: str = "system", reason: str = "", expect_s: int = 120, *, home: Path | None = None,
             origin: str | None = None, req=None) -> dict:
    """Post the notice. Returns {"state": "sent"|"unsupported"|"unreachable"|"refused", ...}; never raises."""
    if what not in WHAT:
        return {"state": "refused", "error": f"what must be one of {', '.join(WHAT)}"}
    origin = origin or _origin(home)
    if not origin:
        return {"state": "unreachable"}
    body = {"what": what, "expect_s": int(expect_s)}
    if reason:
        body["reason"] = " ".join(str(reason).split())[:80]
    code, doc = (req or _http)("POST", origin.rstrip("/") + ROUTE, body)
    if code == 200:
        return {"state": "sent", "notice": doc.get("notice")}
    if code == 0:
        return {"state": "unreachable"}
    if code == 404:
        return {"state": "unsupported"}   # an Agent Service from before the notice
    return {"state": "refused", "error": f"HTTP {code}: {doc.get('error') or ''}".strip()}


def clear(*, home: Path | None = None, origin: str | None = None, req=None) -> dict:
    origin = origin or _origin(home)
    if not origin:
        return {"state": "unreachable"}
    code, _ = (req or _http)("DELETE", origin.rstrip("/") + ROUTE)
    return {"state": "cleared" if code == 200 else "unsupported" if code == 404 else "unreachable" if code == 0
            else "refused"}


def shutdown_reason(run=subprocess.run, reboot_flag: Path = REBOOT_FLAG) -> str | None:
    """Why this computer is going down, or None when it is not (the unit was only stopped, e.g. by hand)."""
    try:
        state = run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        state = ""
    if state != "stopping":
        return None
    return "System update" if reboot_flag.exists() else "System restart"


def shutdown(*, home: Path | None = None, run=subprocess.run, sleep=time.sleep, req=None,
             reboot_flag: Path = REBOOT_FLAG) -> dict:
    reason = shutdown_reason(run, reboot_flag)
    if not reason:
        return {"state": "skipped", "reason": "the computer is not shutting down"}
    out = announce("system", reason, 120, home=home, req=req)
    if out.get("state") == "sent":
        sleep(SHUTDOWN_GRACE_S)
    return out


def unit_text(wam: str) -> str:
    return ("[Unit]\nDescription=WizardOS restart notice (tells open apps before this computer shuts down)\n\n"
            "[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n"
            f"ExecStop={wam} restart-notice shutdown\nTimeoutStopSec=15\n\n"
            "[Install]\nWantedBy=default.target\n")


def ensure_hook(home: Path | None = None, unit_dir: Path | None = None, systemctl: bool = True,
                wam: str | None = None) -> dict:
    """Install or refresh the shutdown unit and start it (its stop step is what runs at shutdown). Only on a box with
    an Agent Service to tell."""
    if not _origin(home):
        return {"state": "skipped", "reason": "no Agent Service on this box"}
    ud = unit_dir or Path.home() / ".config/systemd/user"
    text = unit_text(wam or str(Path.home() / ".local/bin/wam"))
    unit = ud / UNIT
    ud.mkdir(parents=True, exist_ok=True)
    changed = not unit.is_file() or unit.read_text() != text
    if changed:
        unit.write_text(text)
    if systemctl:
        def sc(*a):
            try:
                return subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError):
                return None
        if changed:
            sc("daemon-reload")
        sc("enable", "--now", UNIT)
    return {"state": "ready", "unit": str(unit), "changed": changed}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="wam restart-notice", description="Tell open apps a restart is coming (wizard-os#1650).")
    sub = ap.add_subparsers(dest="command", required=True)
    an = sub.add_parser("announce")
    an.add_argument("--what", choices=WHAT, default="system")
    an.add_argument("--reason", default="")
    an.add_argument("--expect", type=int, default=120, metavar="SECONDS")
    sub.add_parser("clear")
    sub.add_parser("shutdown")
    sub.add_parser("hook")
    a = ap.parse_args(argv)
    if a.command == "announce":
        out = announce(a.what, a.reason, a.expect)
    elif a.command == "clear":
        out = clear()
    elif a.command == "shutdown":
        out = shutdown()
    else:
        out = ensure_hook()
    print(json.dumps(out))
    return 0 if out.get("state") not in ("refused",) else 1
