"""The release's shell and Agent Service images on a stock-Runtipi box (wizard-app-manager#1665).

A WizardOS release pins the Wizard UX and Agent Service images (releases/<v>.json `images`), and says fresh and
alongside installs both run them. A fork box gets them from release_pins.resolve, an alongside box from its own
override (alongside.image_lines). A stock box (wizard-os#822) installs every app from the generated Wizard store
(wizard-app-store `stock`), whose generator runs on a cron that can lag a release by hours: a box installed in that
window ran the previous release's shell (0.3.845 ran 0.3.844's, so wizard-ux#3047 was missing).

So on a stock box wam writes the release's image into its own marked block (`x-wizard-release-image`) of the app's
Runtipi user-config override, which Runtipi merges after the recipe. Only a run that carries release pins
(WIZARD_RELEASE_PINS: the installer) sets or moves the block; any other run leaves it as the last release set it.
When the store's recipe already names the pinned image the block is removed, so a caught-up store needs no override.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import browser_boundary as _bb

MARK = "x-wizard-release-image"


def _store_image(runtipi_root, store: str, app_id: str) -> str:
    """The image the store's recipe names for the app's main service ('' when unreadable)."""
    from .network import load_yaml
    from .release_pins import IMAGE_VARS
    # only the shell/Agent Service ids name a path; the constant key (not app_id itself) keeps CodeQL's path check
    name = next((k for k in IMAGE_VARS if k == app_id), None)
    if name is None or store != "wizardapps":
        return ""
    try:
        doc = load_yaml((Path(runtipi_root) / "repos" / "wizardapps" / "apps" / name / "docker-compose.yml").read_text())
        return str((((doc or {}).get("services") or {}).get(name) or {}).get("image") or "")
    except Exception:   # noqa: BLE001 - an unreadable store copy: pin the release image anyway
        return ""


def wanted(app_id: str) -> tuple[bool, str | None]:
    """(say, image): the image this run pins for the app, a test override (WIZARD_UX_IMAGE, ...) or else the release's
    (None when the release names none). say is False when the run carries no release pins: leave the block as it is."""
    from . import release_pins
    var = release_pins.IMAGE_VARS.get(app_id)
    if not var:
        return False, None
    doc = release_pins.load() or {}
    override = (os.environ.get(var) or "").strip()
    if override:
        if not re.fullmatch(r"[A-Za-z0-9._/:@-]+", override):
            raise ValueError(f"{var}: invalid image reference")
        return True, override
    if not doc:
        return False, None
    im = (doc.get("images") or {}).get(app_id)
    return True, (release_pins.image_ref(im) if im else None)


def block(runtipi_root, store: str, app_id: str) -> tuple[bool, dict | None]:
    """(say, block): the block for the app, None when it needs none (no pin, or the store already names it)."""
    say, image = wanted(app_id)
    if not say or not image or _store_image(runtipi_root, store, app_id) == image:
        return say, None
    return True, {"service": app_id, "environment": {}, "volumes": [], "image": image}


def applies(home, app_id: str) -> bool:
    from . import alongside, release_pins, stock_runtipi
    # alongside writes the whole override with its own image pin (alongside.image_lines)
    return app_id in release_pins.IMAGE_VARS and stock_runtipi.on(home) and not (home and alongside.load(Path(home)))


def pending(home, runtipi_root, store: str, app_id: str) -> bool:
    """True when sync_app would change the app's override (the installed app runs another image than this run pins)."""
    if not applies(home, app_id):
        return False
    say, b = block(runtipi_root, store, app_id)
    if not say:
        return False
    try:
        return _bb.render(_bb.override_path(runtipi_root, store, app_id), b, MARK) is not None
    except ValueError as e:   # a hand-written image or a broken override: the owner's, left as it is
        _note(app_id, e)
        return False


def sync_app(home, runtipi_root, store: str, app_id: str) -> bool:
    """Bring one shell/Agent Service app's override in line with this run's release image. True when it changed."""
    if not applies(home, app_id):
        return False
    say, b = block(runtipi_root, store, app_id)
    if not say:
        return False
    try:
        return _bb.write_overlay(_bb.override_path(runtipi_root, store, app_id), b, MARK)
    except ValueError as e:   # never block an install or update over it (hand_overrides reports such an override)
        _note(app_id, e)
        return False


def _note(app_id: str, e: Exception) -> None:
    import sys
    print(f"note: {app_id} keeps its own override, not the release's image ({str(e)[:160]})", file=sys.stderr)
