"""Apps only this box has, on a move to stock Runtipi and after it (#1922).

The stock Wizard store is generated from the App Index, so an app the owner's agent built here (`local/<id>`) or that
the owner installed straight from their own GitHub repo or a link is never in it. Such an app moves with the box: its
installed recipe, in the shape stock Runtipi runs (stock_recipe), is laid into this box's copy of the store folder
(repos/wizardapps/apps/<id>), the way `agent_builds` installs one on a stock box. Its app URN stays, so its data,
address, grants, networks and jobs stay too. Nothing leaves the box: the recipe is an untracked folder in a local clone that is
only ever pulled.

Everything here decides from records on the box (`.wizard-source` of the installed copy). An app is carried only when
that record says it is the owner's own; anything else missing from the store stops the move before it changes anything.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import yaml

from . import packaging, recipe_dir, slots, stock_recipe, wizardmd

STORE = "wizardapps"
OWN_SOURCES = ("owner-private", "link")            # what private.prepare records for an owner's repo or link
RECIPE = ("docker-compose.yml", "config.json")     # the two files that differ between the App Manager and stock


def source(folder: Path) -> dict:
    """The folder's `.wizard-source` record; {} when there is none or it can't be read."""
    try:
        doc = json.loads((Path(folder) / ".wizard-source").read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _repo(src: dict) -> str:
    return src["repo"] if isinstance(src.get("repo"), str) else ""


def is_local(src: dict) -> bool:
    return src.get("local") is True or _repo(src).startswith("local/")


def is_private(src: dict) -> bool:
    """The owner's own app: built on this box, or installed from their own repo or a link. Never an app WizardOS
    installs itself: one that is in no index is fetched as `owner-private` too, and releases before 25 Oct 2026 wrote
    `private` with no source for every default (repo_moves._release_record), so `private` alone proves nothing."""
    if is_local(src):
        return True
    repo = _repo(src).lower()
    return bool(repo) and src.get("private") is True and src.get("source") in OWN_SOURCES and repo not in official()


def official() -> set[str]:
    """The repos of the apps WizardOS installs by itself (the spots' defaults, as this box's release names them)."""
    repos = [(d or {}).get("repo") for d in slots.load_defaults().values()]
    return {r.lower() for r in [*repos, *slots.RETIRED_REPOS.values()] if isinstance(r, str)}


def missing_reason(src: dict) -> str:
    """Why an app that is not in the stock store can't come along either (only for one that is not private)."""
    if not _repo(src):
        return "this box has no record of where it came from"
    if src.get("private") is True and src.get("source") is None:
        return f"an old install from {_repo(src)}, which doesn't say if it is a store app or the owner's own"
    return f"a store app, from {_repo(src)}"


def collision(mine: dict, theirs: dict) -> str | None:
    """The stock store has an app of this id: why it is another app than the owner's installed one, or None. A
    private repo published later by the same owner is the same app (store_selection follows the same rule)."""
    if not is_private(mine):
        return None
    a, b = _repo(mine).lower(), _repo(theirs).lower()
    if a == b or (not is_local(mine) and a.split("/")[0] == b.split("/")[0]):
        return None
    return (f"this box runs its own app ({a or 'built here'}), the stock store has another one by that name "
            f"({b or 'unknown'})")


def compiled(root: Path, app_id: str) -> tuple[dict, dict]:
    """(compose, config.json) of the installed app as stock Runtipi must get them. StockRecipeError, in words for
    the owner, when stock Runtipi can't run it."""
    root = Path(root)
    d = root / "apps" / STORE / app_id
    try:
        cfg = json.loads((d / "config.json").read_text())
        doc = yaml.safe_load((d / "docker-compose.yml").read_text())
        wizard_md = d / "wizard.md"
        manifest = wizardmd.front_matter(wizard_md.read_text()) if wizard_md.is_file() else {}
        commit_file = d / ".wizard-commit"
        commit = commit_file.read_text().strip() if commit_file.is_file() else ""
    except (OSError, ValueError, yaml.YAMLError) as e:
        raise stock_recipe.StockRecipeError(f"its recipe can't be read ({type(e).__name__})") from None
    if not isinstance(cfg, dict) or cfg.get("id") != app_id or not isinstance(cfg.get("tipi_version"), int):
        raise stock_recipe.StockRecipeError("its config.json names no version or another app")
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict) or not services or not all(isinstance(s, dict) for s in services.values()):
        raise stock_recipe.StockRecipeError("its docker-compose.yml has no services")
    if any(s.get("build") for s in services.values()):
        raise stock_recipe.StockRecipeError("it builds its image on this box, and stock Runtipi only downloads images")
    if (doc.get("x-runtipi") or {}).get("overrides"):    # the App Manager merged these first; stock_recipe doesn't
        raise stock_recipe.StockRecipeError("its recipe has separate parts per processor type")
    for s in services.values():                          # the App Manager never let a recipe route itself
        labels = s.get("labels")
        if isinstance(labels, dict):
            s["labels"] = {k: v for k, v in labels.items() if not str(k).lower().startswith("traefik.")}
        elif isinstance(labels, list):
            s["labels"] = [x for x in labels if not str(x).lower().startswith("traefik.")]
    src = packaging.source_dir(packaging.app_data_root(root), STORE, app_id, commit)
    if "APP_SOURCE_DIR" in repr(doc) and not (commit and src.is_dir()):
        raise stock_recipe.StockRecipeError("its source copy is not on this box any more")
    return stock_recipe.compose(doc, root, src), stock_recipe.config(cfg, manifest)


def refusal(root: Path, app: dict) -> str | None:
    """Why the owner's own app {id, status} can't be carried, or None."""
    if app["status"] not in ("running", "stopped"):
        return f"it is {app['status'] or 'in an unknown state'} right now"
    try:
        compiled(root, app["id"])
    except stock_recipe.StockRecipeError as e:
        return str(e)
    return None


def carry(root: Path, store_dir: Path, app_id: str) -> None:
    """Lay the installed app's stock-shaped recipe into the downloaded store (still in the Wizard home)."""
    compose, cfg = compiled(root, app_id)
    dst = Path(store_dir) / "apps" / app_id
    shutil.copytree(Path(root) / "apps" / STORE / app_id, dst, symlinks=True)
    dst.chmod(0o755)
    texts = (yaml.safe_dump(compose, sort_keys=False), json.dumps(cfg, indent=2) + "\n")
    for name, text in zip(RECIPE, texts, strict=True):
        (dst / name).unlink()
        (dst / name).write_text(text)


def keep_recipes(root: Path) -> list[str]:
    """On a stock box: put the store folder's recipe of each installed private app back when it is gone (Runtipi
    downloads the whole store again after a failed pull) or another app's (the store published one by that name).
    The installed copy is the record. Returns the ids put back."""
    root = Path(root)
    installed, store = root / "apps" / STORE, root / "repos" / STORE / "apps"
    if not installed.is_dir() or not store.is_dir():
        return []
    out = []
    for d in sorted(installed.iterdir()):
        mine = source(d)
        if not recipe_dir.NAME.fullmatch(d.name) or not is_private(mine) or not (d / "config.json").is_file():
            continue
        dst = store / d.name
        if (dst / "config.json").is_file() and not collision(mine, source(dst)):
            continue
        tmp = recipe_dir.staging(dst)
        try:
            shutil.copytree(d, tmp, symlinks=True)
            recipe_dir.replace(tmp, dst)
            out.append(d.name)
        except (OSError, RuntimeError, shutil.Error) as e:   # tried again on the next round
            recipe_dir.discard(tmp, dst)
            print(f"note: {d.name}'s own recipe not put back in the store folder ({str(e)[:160]})", file=sys.stderr)
    return out
