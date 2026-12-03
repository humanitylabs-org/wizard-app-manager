"""Apps a new box gets once from the App Store at install time (WAM#1279).

`defaults.json` `fresh_install.apps` lists them (today: Tinfoil, so Welcome's private AI "Yes" opens its sign-in at
once instead of installing it first). They are ordinary App Store apps, not release defaults: they update like any
app the owner installed, and an owner may uninstall them.

The installer (`wam bootstrap`) decides once per box, from what was installed before that run, whether the box is new
and writes the answer to `<home>/fresh-install-apps.json`. A new box keeps each listed app as due until it installed
once; an installer run that could not install it (index unreachable) tries again on the next run. Once installed, an
app is never put back by this step, so an owner's uninstall holds. A box that already ran Wizard gets nothing here.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import slots

STATE = "fresh-install-apps.json"


def wanted(path: Path = slots.DEFAULTS_FILE) -> list[dict]:
    rows = (json.loads(Path(path).read_text()).get("fresh_install") or {}).get("apps") or []
    return [r for r in rows if isinstance(r, dict) and r.get("app")]


def is_new_box(installed, core, defaults) -> bool:
    """Same test as browser_boundary.settle_new_box: no shell / Agent Service yet, nothing but Wizard's defaults."""
    installed = set(installed)
    return not (installed & set(core)) and not (installed - set(defaults))


def _read(home: Path) -> dict | None:
    try:
        doc = json.loads((Path(home) / STATE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _write(home: Path, doc: dict) -> None:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / (STATE + ".new")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, home / STATE)


def done(home) -> set[str]:
    """App ids this step installed (or found installed) on this box."""
    return {str(a) for a in ((_read(home) or {}).get("done") or [])}


def run(home, before, core, defaults, install, installed_now, apps: list[dict] | None = None) -> dict | None:
    """Install the due fresh-install apps. `before`: app ids installed before this installer run (None = unknown,
    then nothing is decided). `install(ref)` installs one app (raises on failure); `installed_now()` lists app ids.
    Returns {installed, failed} for this run, or None when nothing was due. Never raises for one app's failure."""
    doc = _read(home)
    if doc is None:
        apps = wanted() if apps is None else apps
        if before is None or not apps:
            return None
        new = is_new_box(before, core, defaults)
        doc = {"new_box": new, "decided_at": int(time.time()), "due": [a["app"] for a in apps] if new else [],
               "done": []}
        _write(home, doc)
    due = [a for a in doc.get("due") or [] if a not in (doc.get("done") or [])]
    if not due:
        return None
    rows = {a["app"]: a for a in (wanted() if apps is None else apps)}
    have = set(installed_now())
    out = {"installed": [], "failed": {}}
    for app_id in due:
        if app_id not in have:
            ref = (rows.get(app_id) or {}).get("repo") or app_id
            try:
                install(ref)
                out["installed"].append(app_id)
            except (Exception, SystemExit) as e:  # noqa: BLE001 - one app never stops the installer
                out["failed"][app_id] = str(e)[:200]
                print(f"note: {app_id} not installed yet ({str(e)[:160]}); the next installer run tries again, "
                      f"or install it from the App Store", file=sys.stderr)
                continue
        doc.setdefault("done", []).append(app_id)
    _write(home, doc)
    return out
