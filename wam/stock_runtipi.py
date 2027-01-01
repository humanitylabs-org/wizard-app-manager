"""The stock-Runtipi switch (wizard-os#822, cut phase 1: stock Runtipi replaces the App Manager fork).

Off by default. With it off nothing changes: wam talks to the App Manager (the Runtipi fork) exactly as before.
On, wam itself keeps the work the fork's backend did that stock Runtipi has no place for, starting with the app
grants and connections (wam/stock_grants.py): the owner API the fork served under /apps/wizard/... and
/apps/<id>:wizardapps/... is answered by wam, from the same state file the fork kept.

The switch is on when either
  - the environment says so: WIZARD_STOCK_RUNTIPI=1 (also true/on/yes), or
  - the Wizard home holds stock-runtipi.json with {"on": true} (what the installer writes on a stock box).
WIZARD_STOCK_RUNTIPI=0 (false/off/no) turns it off whatever the file says.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ENV = "WIZARD_STOCK_RUNTIPI"
FILE = "stock-runtipi.json"
_ON = ("1", "true", "on", "yes")
_OFF = ("0", "false", "off", "no")


def _home(home: Path | None) -> Path:
    if home is not None:
        return Path(home)
    return Path(os.environ.get("WIZARD_OS_HOME", Path.home() / ".wizard-os")).expanduser()


def on(home: Path | None = None) -> bool:
    v = os.environ.get(ENV, "").strip().lower()
    if v in _ON:
        return True
    if v in _OFF:
        return False
    try:
        doc = json.loads((_home(home) / FILE).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("on") is True


def recipe_args(home: Path | None = None) -> dict:
    """What private.prepare needs so that a recipe it writes into the store folder fits the Runtipi this box runs."""
    return {"stock": True} if on(home) else {}


# ------------------------------------------------------------------ the store a stock box installs from
# The installer switch (WIZARD_STOCK_RUNTIPI=1) adds this git store to stock Runtipi as `wizardapps`, the slug every
# Wizard urn uses. It is generated from the Wizard App Index by wizard-app-store (scripts/stock-store, its `stock`
# branch): every app's runtipi folder at its approved commit, plus wizard.md, .wizard-source and .wizard-commit.
# WIZARD_STOCK_STORE points a box at another branch or fork (a trial store).
STORE_ENV = "WIZARD_STOCK_STORE"
STORE_URL = "https://github.com/humanitylabs-org/wizard-app-store/tree/stock"


def store_url() -> str:
    return (os.environ.get(STORE_ENV) or "").strip() or STORE_URL


def write_marker(home: Path | None = None, store: str | None = None, by: str | None = None) -> Path:
    """What the installer leaves on a stock box: the switch (on), the store it was installed from and, when the
    WizardOS release turned it on (not the owner), `by: release`, so a later release can turn it off again."""
    h = _home(home)
    h.mkdir(parents=True, exist_ok=True)
    p = h / FILE
    tmp = p.with_name(p.name + ".tmp")
    doc = {"on": True, "store": store or store_url(), **({"by": by} if by else {})}
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, p)
    return p


# ------------------------------------------------------------------ the release setting (wizard-os#822 ask 4)
# A WizardOS release can ship stock Runtipi to one channel: `"stock_runtipi": {"channels": ["latest"]}` in
# releases/<v>.json moves every box on For testers (channel `latest`) to stock Runtipi on its next update, and a later
# release without it moves those boxes back. Boxes on For everyone (`stable`) only move once a release names `stable`
# too. The owner's own choice always wins: WIZARD_STOCK_RUNTIPI=1/0 at install, and a box the owner moved (its marker
# has no `by: release`) is never moved back by a release. A release move the box refuses or that fails is held for
# that release (stock-move-held.json), so the box keeps updating on the App Manager and tries again on the next one.
RELEASE_KEY = "stock_runtipi"
HELD = "stock-move-held.json"
CHANNELS = ("stable", "latest")


def box_channel(home: Path | None = None) -> str:
    """The channel this update follows, read like get.sh does: WIZARD_CHANNEL, then updates.json, then latest (#1672)."""
    v = os.environ.get("WIZARD_CHANNEL", "").strip()
    if v in CHANNELS:
        return v
    try:
        c = json.loads((_home(home) / "updates.json").read_text()).get("channel")
    except (OSError, ValueError, AttributeError):
        c = None
    return c if c in CHANNELS else "latest"


def release_wants(doc, channel: str) -> bool:
    s = doc.get(RELEASE_KEY) if isinstance(doc, dict) else None
    chans = s.get("channels") if isinstance(s, dict) else None
    return isinstance(chans, list) and channel in chans


def _release_doc(pins: str | None):
    path = pins if pins is not None else os.environ.get("WIZARD_RELEASE_PINS", "")
    if not path:
        return None                                   # an unpinned run (WAM_REF): the release has no say
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _marker(home: Path | None) -> dict:
    try:
        doc = json.loads((_home(home) / FILE).read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def held(home: Path | None, version) -> str | None:
    """Why the release move was held for this release version, or None."""
    try:
        doc = json.loads((_home(home) / HELD).read_text())
    except (OSError, ValueError):
        return None
    if isinstance(doc, dict) and version and doc.get("release") == str(version):
        return str(doc.get("reason") or "held")
    return None


def hold(home: Path | None = None, reason: str = "", pins: str | None = None) -> Path:
    """Record that this release's move to stock Runtipi did not happen (refused or failed): the box stays on the App
    Manager and tries again with the next release."""
    doc = _release_doc(pins) or {}
    h = _home(home)
    h.mkdir(parents=True, exist_ok=True)
    p = h / HELD
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"release": str(doc.get("version") or ""), "reason": reason.strip()[-600:]},
                              indent=2) + "\n")
    os.replace(tmp, p)
    return p


def marker_by(choice_by: str, home: Path | None = None) -> str | None:
    """The `by` the installer records: `release` when the release moved the box (or moved it earlier and the box is
    still stock on its own marker); nothing when the owner chose it (WIZARD_STOCK_RUNTIPI)."""
    if choice_by == "release":
        return "release"
    if choice_by == "marker" and _marker(home).get("by") == "release":
        return "release"
    return None


def installer_choice(home: Path | None = None, pins: str | None = None) -> tuple[str, str]:
    """(stock, by) for an installer run: stock "1"/"0"; by "env" (WIZARD_STOCK_RUNTIPI), "marker" (the box is stock),
    "release" (the release moves it to stock, or, with "0", back to the App Manager), "held" or ""."""
    v = os.environ.get(ENV, "").strip().lower()
    if v in _ON:
        return "1", "env"
    if v in _OFF:
        return "0", "env"
    doc = _release_doc(pins)
    wants = release_wants(doc, box_channel(home)) if doc is not None else None
    mark = _marker(home)
    if mark.get("on") is True:
        if mark.get("by") == "release" and wants is False:
            return "0", "release"
        return "1", "marker"
    if wants and doc is not None:
        if held(home, doc.get("version")):
            return "0", "held"
        return "1", "release"
    return "0", ""


def marker_store(home: Path | None = None) -> str | None:
    try:
        doc = json.loads((_home(home) / FILE).read_text())
    except (OSError, ValueError):
        return None
    s = doc.get("store") if isinstance(doc, dict) else None
    return s if isinstance(s, str) and s.strip() else None


def box_store_url(home: Path | None = None) -> str:
    """The environment wins (an installer run), then the store this box was installed with, then the default."""
    return (os.environ.get(STORE_ENV) or "").strip() or marker_store(home) or STORE_URL


class NotInStore(LookupError):
    pass


def record(root: Path, store: str, app_id: str) -> dict:
    """An index-like record for one app, read from the git store Runtipi cloned (repos/<store>/apps/<id>), so an
    install on a stock box never asks the App Index: {id, repo, uses, provides, install: {commit}, commit, source}."""
    import re
    from . import wizardmd
    # Ids and store slugs are single path names (Runtipi's own rule), so the folder stays inside the store.
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", app_id or "") or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", store or ""):
        raise NotInStore(f"'{app_id}' is not an app id in the Wizard store ({store})")
    base = os.path.normpath(os.path.join(str(root), "repos", store, "apps"))
    full = os.path.normpath(os.path.join(base, app_id))
    if not full.startswith(base + os.sep):
        raise NotInStore(f"'{app_id}' is not an app id in the Wizard store ({store})")
    d = Path(full)
    if not (d / "config.json").is_file():
        raise NotInStore(f"no app with id '{app_id}' in the Wizard store ({store})")
    try:
        manifest = wizardmd.front_matter((d / "wizard.md").read_text())
    except (OSError, ValueError):
        manifest = {}
    try:
        src = json.loads((d / ".wizard-source").read_text())
    except (OSError, ValueError):
        src = {}
    try:
        commit = (d / ".wizard-commit").read_text().strip()
    except OSError:
        commit = ""
    lst = lambda v: [str(x) for x in v] if isinstance(v, list) else []  # noqa: E731
    return {"id": app_id, "repo": str(src.get("repo") or manifest.get("repo") or ""),
            "name": manifest.get("name") or app_id, "uses": lst(manifest.get("uses")),
            "provides": lst(manifest.get("provides")), "install": {"commit": commit}, "commit": commit,
            "source": "stock-store"}
