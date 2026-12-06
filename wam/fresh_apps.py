"""Apps a new box gets once from the App Store at install time (WAM#1279).

`defaults.json` `fresh_install.apps` lists them (today: Tinfoil, so Welcome's private AI "Yes" opens its sign-in at
once instead of installing it first). They are ordinary App Store apps, not release defaults: they update like any
app the owner installed, and an owner may uninstall them.

The installer (`wam bootstrap`) decides once per box, from what was installed before that run, whether the box is new
and writes the answer to `<home>/fresh-install-apps.json`. A new box keeps each listed app as due until it installed
once; an installer run that could not install it (index unreachable) tries again on the next run. Once installed, an
app is never put back by this step, so an owner's uninstall holds. A box that already ran Wizard gets nothing here.

A row with a `switch` (Messenger, WAM#1281, switch wizard/messenger-default, off by default) is only listed while that
switch is on. A new box is on For everyone and has no switches yet, so for a fresh install the row's `env` installer
setting (`WIZARD_MESSENGER_DEFAULT=1`, forwarded by get.sh) turns it on; on a For testers box the owner's switch does.
While on, the box gets that app once the same way, also a box that already ran Wizard (the switch means "this box gets
it like a new box"). While off, nothing about it is read or installed, and a due-but-not-installed one waits.

A switched row with `"new_box": true` (Messenger, try-wizard#308: "preinstall it on every new Wizard") is also due on
every new box with its switch off, exactly like an unswitched row; the switch still gives it to a box that already ran
Wizard. Its installer setting set to 0 (`WIZARD_MESSENGER_DEFAULT=0`) leaves it off that new box (the Mac disk build:
Messenger makes its own keys, so each Mac installs it at its first start instead of sharing the disk's).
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


def rows(path: Path = slots.DEFAULTS_FILE) -> list[dict]:
    """Every `fresh_install.apps` row, switched or not."""
    out = (json.loads(Path(path).read_text()).get("fresh_install") or {}).get("apps") or []
    return [r for r in out if isinstance(r, dict) and r.get("app")]


def env_on(row: dict) -> bool:
    """The row's installer setting is 1 in this run (e.g. WIZARD_MESSENGER_DEFAULT=1)."""
    return bool(row.get("env")) and os.environ.get(str(row["env"]), "").strip() == "1"


def env_off(row: dict) -> bool:
    """The row's installer setting is 0 in this run (e.g. WIZARD_MESSENGER_DEFAULT=0)."""
    return bool(row.get("env")) and os.environ.get(str(row["env"]), "").strip() == "0"


def new_box_defaults(path: Path = slots.DEFAULTS_FILE) -> list[dict]:
    """Switched rows every new box gets even with the switch off (`new_box: true`), unless this run's setting is 0."""
    return [r for r in rows(path) if r.get("switch") and r.get("new_box") is True and not env_off(r)]


def switch_on(row: dict, home=None) -> bool:
    """A switched row is on when its installer setting is 1 (a fresh install: no switches exist yet) or the owner
    turned its feature switch on (For testers only; feature_switches.is_on is False on any read error)."""
    tid = row.get("switch")
    if not tid:
        return True
    if env_on(row):
        return True
    if env_off(row):   # an explicit 0 (the Mac disk build) wins over a switch an image may carry
        return False
    from . import feature_switches
    return feature_switches.is_on(str(tid), home, timeout=4)


def wanted(path: Path = slots.DEFAULTS_FILE, home=None) -> list[dict]:
    """The rows this box installs now: every unswitched row, and a switched one only while its switch is on."""
    return [r for r in rows(path) if switch_on(r, home)]


def switched_on(home=None, path: Path = slots.DEFAULTS_FILE) -> list[dict]:
    """The switched rows that are on right now (the hourly tick acts only on these)."""
    return [r for r in rows(path) if r.get("switch") and switch_on(r, home)]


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
    switched_off, defaulted = set(), []
    if apps is None:
        apps = wanted(home=home)
        switched_off = {r["app"] for r in rows() if r.get("switch")} - {a["app"] for a in apps}
        defaulted = [r for r in new_box_defaults() if r["app"] in switched_off]
    doc = _read(home)
    if doc is None:
        if before is None or not (apps or defaulted):
            return None
        new = is_new_box(before, core, defaults)
        due = [a["app"] for a in apps if new or a.get("switch")]
        doc = {"new_box": new, "decided_at": int(time.time()),
               "due": due + [r["app"] for r in defaulted if new and r["app"] not in due], "done": []}
    else:
        # A switched app whose switch is on now (WAM#1281): due once, whenever this box was decided.
        doc["due"] = [*(doc.get("due") or []), *(a["app"] for a in apps if a.get("switch")
                                                and a["app"] not in (doc.get("due") or [])
                                                and a["app"] not in (doc.get("done") or []))]
    # An installer setting is gone on the next run (Codex P2): an app it asked for stays due until it installed,
    # so a failed first try is retried by the next installer run like any fresh-install app.
    asked = [a["app"] for a in apps if a.get("switch") and env_on(a) and a["app"] not in (doc.get("asked") or [])]
    if asked:
        doc["asked"] = [*(doc.get("asked") or []), *asked]
    if doc != _read(home):
        _write(home, doc)
    # A new-box default (try-wizard#308) stays due on the new box it was decided for, switch or not.
    kept = {r["app"] for r in defaulted} if doc.get("new_box") else set()
    due = [a for a in doc.get("due") or [] if a not in (doc.get("done") or [])
           and (a not in switched_off or a in (doc.get("asked") or []) or a in kept)]
    if not due:
        return None
    rows_by_id = {**{r["app"]: r for r in rows()}, **{a["app"]: a for a in apps}}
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


def spawn(home=None, popen=None) -> str | None:
    """Run `wam fresh-apps` detached (its own session), so a switch flip returns at once and the install outlives the
    request (WAM#1281). Best effort: otherwise the hourly tick or the next installer run does it."""
    import subprocess
    popen = popen or subprocess.Popen
    try:
        from .updates import _home
        h = _home(home)
        h.mkdir(parents=True, exist_ok=True)
        with (h / LOG).open("a") as log:
            popen([sys.executable, "-m", "wam", "fresh-apps", "--switched"], cwd=str(Path(__file__).resolve().parent.parent),
                  stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        return "started"
    except OSError:
        return None


def switches() -> set[str]:
    """Feature switch ids that gate a fresh-install app (feature_switches acts on their flip)."""
    try:
        return {str(r["switch"]) for r in rows() if r.get("switch")}
    except (OSError, ValueError):
        return set()
