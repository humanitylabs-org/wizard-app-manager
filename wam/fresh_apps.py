"""Apps a new box gets once from the App Store at install time (WAM#1279).

`defaults.json` `fresh_install.apps` lists them (today: Tinfoil and Messenger). They are ordinary App Store apps,
not release defaults: they update like any app the owner installed, and an owner may uninstall them.

The installer (`wam bootstrap`) decides once per box, from what was installed before that run, whether the box is
new and writes the answer to `<home>/fresh-install-apps.json`. A plain row (no `every_box`, e.g. Tinfoil) is due
only on a new box: a box that already runs Wizard gets nothing for it. Once installed, an app is never put back by
this step, so an owner's uninstall holds; an installer run that could not install it (index unreachable) tries
again on the next run. Only the installer writes a box's first record: the hourly catch-up (`wam fresh-apps`) can
fire while a new box's installer still runs, and deciding then made it a "not new" box with no Tinfoil (WAM#1739).

A row with `"every_box": true` (Messenger, WAM#1281, on for everyone since 9 Dec 2026 — James said yes, no switch
left) is due once on EVERY box, new or already running: the first installer or `wam fresh-apps` run with this code
on a box decides it, same as a new box's defaults, and that decision (due or, below, skipped) is permanent for that
box. Its `env` installer setting (`WIZARD_MESSENGER_DEFAULT`) set to `0` on the run that decides it skips it on that
one box (the Mac disk build: Messenger makes its own keys, so each Mac installs it at its first start instead of
sharing the disk's copy); once skipped that way the box stays skipped even after the setting is gone, so a later
run (an update, with no setting) never re-adds it. With no `env` setting, or any other value, the row is simply due.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import slots

STATE = "fresh-install-apps.json"
LOG = "fresh-install-apps.log"
OUTCOME = "install-outcome.json"


def rows(path: Path = slots.DEFAULTS_FILE) -> list[dict]:
    """Every `fresh_install.apps` row."""
    out = (json.loads(Path(path).read_text()).get("fresh_install") or {}).get("apps") or []
    return [r for r in out if isinstance(r, dict) and r.get("app")]


def env_off(row: dict) -> bool:
    """The row's installer setting is explicitly 0 in this run (e.g. WIZARD_MESSENGER_DEFAULT=0): skip it now."""
    return bool(row.get("env")) and os.environ.get(str(row["env"]), "").strip() == "0"


def wanted(path: Path = slots.DEFAULTS_FILE) -> list[dict]:
    """Every `fresh_install.apps` row this box would consider now (same as `rows()`; kept as the module's test
    and monkeypatch seam, e.g. tests/conftest.py's `_no_fresh_install_apps`)."""
    return rows(path)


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


def installer_finished(home) -> bool:
    """The installer has finished on this box at least once (install.sh writes install-outcome.json at its end)."""
    return (Path(home) / OUTCOME).is_file()


def run(home, before, core, defaults, install, installed_now, apps: list[dict] | None = None,
        decide: bool = True) -> dict | None:
    """Install the due fresh-install apps. `before`: app ids installed before this installer run (None = unknown,
    then nothing is decided). `install(ref)` installs one app (raises on failure); `installed_now()` lists app ids.
    `decide=False`: never write a box's first record (a catch-up that may run while the installer still installs).
    Returns {installed, failed} for this run, or None when nothing was due. Never raises for one app's failure."""
    all_rows = apps if apps is not None else wanted()
    doc = _read(home)
    if doc is None:
        if before is None or not all_rows or not decide:
            return None
        new = is_new_box(before, core, defaults)
        due, skipped = [], []
        for a in all_rows:
            if a.get("every_box"):
                (skipped if env_off(a) else due).append(a["app"])
            elif new:
                due.append(a["app"])
        doc = {"new_box": new, "decided_at": int(time.time()), "due": due, "done": [], "skipped": skipped}
    else:
        # Catch up a box whose record predates an `every_box` row (WAM#1281): decide it once, permanently.
        seen = {*(doc.get("due") or []), *(doc.get("done") or []), *(doc.get("skipped") or [])}
        add_due, add_skipped = [], []
        for a in all_rows:
            if a.get("every_box") and a["app"] not in seen:
                (add_skipped if env_off(a) else add_due).append(a["app"])
        if add_due:
            doc["due"] = [*(doc.get("due") or []), *add_due]
        if add_skipped:
            doc["skipped"] = [*(doc.get("skipped") or []), *add_skipped]
    if doc != _read(home):
        _write(home, doc)
    due = [a for a in doc.get("due") or [] if a not in (doc.get("done") or [])]
    if not due:
        return None
    rows_by_id = {**{r["app"]: r for r in rows()}, **{a["app"]: a for a in all_rows}}
    have = set(installed_now())
    out = {"installed": [], "failed": {}}
    for app_id in due:
        if app_id not in have:
            ref = (rows_by_id.get(app_id) or {}).get("repo") or app_id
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
