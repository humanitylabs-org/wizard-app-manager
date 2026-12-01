"""Ordinary WizardOS updates move an existing box to the approved Hermes (wizard-app-manager#1185, #1210).

When the release an update installs pins exactly the shared lock's Hermes and agent recipe and the lock is an
approved promotion (hermes_lock.promoted: 7-day age, canary, rollback, James's approval are the lock's own gate),
`release_updates` moves `hermes-agent` to that recipe like any other release default, Update now and Automatic
alike, on every channel (For everyone and For testers), with no env var and no switch (James, #1210: the lock's
approved promotion is his approval). A frozen lock, no promotion, or a release on any other pin leaves Hermes alone;
then only an operator's explicit `WIZARD_HERMES_PROMOTION` moves it (hermes_lock.authorize), as before. Freezing the
lock is the undo.

Running work: the update's wait rules (#696, updates.status `impact`/`waiting_for`) come from the release diff. Two
releases that both pin the new Hermes look like no Hermes change, yet this update restarts Hermes on a box still on
the older recipe, so `widen()` counts such an update as touching Hermes: Update now waits, Automatic skips.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

APP = "hermes-agent"


def promotion(release: dict | None) -> str | None:
    """The lock's approved promotion id when `release` pins it exactly, else None (never raises)."""
    from . import hermes_lock
    try:
        return hermes_lock.promoted(release)
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        return None


def due(c, release: dict | None) -> str | None:
    """The promotion id an update installing `release` may move `hermes-agent` to without the env var, else None."""
    pid = promotion(release)
    if not pid:
        return None
    print(f"note: Hermes follows the release's approved promotion {pid}", file=sys.stderr)
    return pid


def authorize(pid: str | None = None) -> str:
    """hermes_lock.authorize, also passing an approved promotion handed over by release_updates (`pid` must be the
    lock's own approved promotion id). Raises ValueError like hermes_lock.authorize."""
    from . import hermes_lock
    if pid:
        doc = hermes_lock.load()
        p = doc.get("promotion")
        if doc["state"] == "approved" and isinstance(p, dict) and p.get("id") == pid:
            return pid
    return hermes_lock.authorize()


def _installed_commit(home: Path | None) -> str | None:
    from .updates import _home
    try:
        apps = json.loads((_home(home) / "apps.json").read_text()).get("apps") or []
    except (OSError, ValueError, AttributeError):
        return None
    for a in apps:
        if isinstance(a, dict) and a.get("id") == APP:
            return a.get("commit") or ""
    return None


def widen(home: Path | None, imp: dict | None, want: str | None, base: str | None) -> dict | None:
    """`imp` (update_impact.summary) counted as touching Hermes when this update would move this box's installed
    `hermes-agent` (target pins the approved promotion, installed recipe differs)."""
    from . import quick_update, update_impact
    if not imp or update_impact.rank(imp.get("interrupts")) >= update_impact.rank("hermes"):
        return imp
    try:
        have = _installed_commit(home)
        if have is None:
            return imp                       # no hermes-agent app here (e.g. a host Hermes beside WizardOS)
        target = quick_update.release_doc(want, base) if want else None
        doc = target[0] if target else None
        if not doc or not promotion(doc):
            return imp
        if have == ((doc.get("default_apps") or {}).get("agent") or {}).get("commit"):
            return imp
    except Exception:   # noqa: BLE001 - a status read must never fail because of this hint
        return imp
    return {**imp, "impact": update_impact.strongest(imp.get("impact"), "hermes"), "interrupts": "hermes",
            "parts": sorted(set(imp.get("parts") or []) | {APP})}
