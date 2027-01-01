"""Apps only this box has, on a move to stock Runtipi and after it (#1922).

The stock Wizard store is generated from the App Index, so an app the owner's agent built here (`local/<id>`) or that
the owner installed straight from their own GitHub repo or a link is never in it. Such an app moves with the box: its
installed recipe, in the shape stock Runtipi runs (stock_recipe), is laid into this box's copy of the store folder
(repos/wizardapps/apps/<id>), the way `agent_builds` installs one on a stock box. Its app URN stays, so its data,
address, grants, networks and jobs stay too. Nothing leaves the box: the recipe is an untracked folder in a local
clone that is only ever pulled.

`sort` decides once, before the first change, whose app each installed one is, from records on the box
(`.wizard-source` of the installed copy): the store's, the owner's own, or neither, which stops the move. Each own app's
finished recipe is then kept in the Wizard home (KEPT). The end of the move and every later repair of the store folder
read only that copy, never the folder the move is changing.
"""
from __future__ import annotations

import filecmp
import json
import os
import shutil
import sys
from pathlib import Path

import yaml

from . import dirswap, index, packaging, recipe_dir, release_pins, slots, stock_recipe, wizardmd

STORE = "wizardapps"
OWN_SOURCES = ("owner-private", "link")            # what private.prepare records for an owner's repo or link
KEPT = "own-recipes"                              # in the Wizard home: one finished recipe folder per own app
RECIPE = ("docker-compose.yml", "config.json")     # the two files that differ between the App Manager and stock


def parsed(text: str | None) -> dict:
    """A `.wizard-source` record; {} when there is none or it can't be read."""
    try:
        doc = json.loads(text or "")
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def source(folder: Path) -> dict:
    try:
        return parsed((Path(folder) / ".wizard-source").read_text())
    except (OSError, UnicodeDecodeError):
        return {}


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


def _first_party(repo: str) -> bool:
    return repo.split("/")[0] in index.FIRST_PARTY


def _replaced(app_id: str, old: str, new: str) -> bool:
    """The release being installed says its default `app_id`, from `new`, takes over from the repo `old`."""
    try:
        rows = [r for r in (release_pins.load().get("default_apps") or {}).values() if r and r.get("app") == app_id]
    except (OSError, ValueError):
        return False
    return any(str(r.get("repo")).lower() == new and old in [str(x).lower() for x in r.get("replaces") or []]
               for r in rows)


def same_app(app_id: str, mine: dict, theirs: dict, commit: str, store_commit: str) -> bool:
    """The installed app is the one the stock store has by this id, by what both records show: the same repo, the same
    commit, or a WizardOS app that is known to have moved to another of its repos."""
    if is_local(mine):
        return False
    a, b = _repo(mine).lower(), _repo(theirs).lower()
    if (a and a == b) or (commit and commit == store_commit):
        return True
    if not a or not b:
        return False
    if _replaced(app_id, a, b):
        return True
    # An app of WizardOS's own publishers that now comes from another of their repos. An owner-private or old record
    # shows that only for the apps WizardOS installs itself (is_private).
    public = mine.get("private") is not True or mine.get("source") in ("standard", "stock-store")
    return _first_party(a) and _first_party(b) and (public or app_id in slots.system_apps() or b in official())


def sort(app_id: str, mine: dict, theirs: dict | None, commit: str = "", store_commit: str = "") -> tuple[str, str]:
    """(kind, why) of an installed app; `theirs`: the stock store's record of the app by that id, None without one.
    store: the stock store has it. own: the owner's own, in no store. missing: not in the stock store and not known to
    be the owner's own. conflict: the stock store has an app by that id, and it can't be shown to be this one."""
    repo = _repo(mine)
    unclear = ("this box has no record of where it came from" if not repo else
               f"an old install from {repo}, which doesn't say if it is a store app or the owner's own"
               if mine.get("private") is True and mine.get("source") is None else "")
    if theirs is None:
        if is_private(mine) and app_id not in slots.system_apps():
            return "own", ""
        return "missing", unclear or f"a store app, from {repo}"
    if same_app(app_id, mine, theirs, commit, store_commit):
        return "store", ""
    other = f"the stock store has an app by that name from {_repo(theirs) or 'an unknown place'}"
    if unclear:
        return "conflict", f"{unclear}; {other}"
    return "conflict", f"this box runs its own app ({repo}); {other}" if is_private(mine) else f"from {repo}; {other}"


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


# ------------------------------------------------------------------ the kept copies

def kept(home: Path, app_id: str) -> Path:
    return Path(home) / KEPT / app_id


def keep_all(home: Path, store_dir: Path, ids: list[str]) -> None:
    """Before the move's first change: keep the recipes `carry` laid into the downloaded store, and no older ones."""
    dst = Path(home) / KEPT
    new = dst.with_name(KEPT + ".new")
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(mode=0o700)
    for app_id in ids:
        shutil.copytree(Path(store_dir) / "apps" / app_id, new / app_id, symlinks=True)
    dirswap.replace_dir(new, dst)


def forget_all(home: Path) -> None:
    """The box runs the App Manager again, which starts a recipe as it was written."""
    shutil.rmtree(Path(home) / KEPT, ignore_errors=True)


def _compose(folder: Path) -> dict:
    try:
        doc = yaml.safe_load((Path(folder) / "docker-compose.yml").read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return doc if isinstance(doc, dict) else {}


def finished(folder: Path) -> bool:
    """The folder's recipe is in the shape stock Runtipi runs (stock_recipe.compose)."""
    doc = _compose(folder)
    svcs = doc.get("services")
    return (isinstance(svcs, dict) and bool(svcs) and not doc.get("volumes") and "APP_SOURCE_DIR" not in repr(doc)
            and all(isinstance(s, dict) and stock_recipe.GRANT_MOUNTS[0] in (s.get("volumes") or [])
                    for s in svcs.values()))


def on_docker_volumes(root: Path, home: Path, app_id: str) -> bool:
    """An app that stock Runtipi itself installed from the unfinished recipe (before #1922) has its data in Docker
    volumes: a finished recipe would start it empty, so its updates keep the form it has. Never an app a move brings."""
    return bool(_compose(Path(root) / "apps" / STORE / app_id).get("volumes")) and not kept(home, app_id).is_dir()


def _same_files(a: Path, b: Path) -> bool:
    def files(d: Path) -> list[str]:
        return sorted(str(p.relative_to(d)) for p in d.rglob("*") if not p.is_dir())
    names = files(a)
    return names == files(b) and not any(filecmp.cmpfiles(a, b, names, shallow=False)[1:])


def _put(src: Path, dst: Path) -> None:
    tmp = recipe_dir.staging(dst)
    try:
        shutil.copytree(src, tmp, symlinks=True)
        recipe_dir.replace(tmp, dst)
    except BaseException:
        recipe_dir.discard(tmp, dst)
        raise


def keep_recipes(root: Path, home: Path) -> list[str]:
    """On a stock box, for each installed own app: keep the finished recipe its store folder holds (an update or a new
    build writes one there), and put the kept one back when that folder is gone (Runtipi downloads the whole store
    again after a failed pull) or holds another app (the store published one by that name). Returns the ids put back."""
    from . import stock_move
    root, home = Path(root), Path(home)
    installed, store = root / "apps" / STORE, root / "repos" / STORE / "apps"
    if stock_move.busy(home) or not installed.is_dir() or not store.is_dir():
        return []
    out = []
    for d in sorted(installed.iterdir()):
        mine = source(d)
        if not recipe_dir.NAME.fullmatch(d.name) or not is_private(mine):
            continue
        dst, copy = store / d.name, kept(home, d.name)
        there = (dst / "config.json").is_file() and _repo(source(dst)).lower() == _repo(mine).lower()
        try:
            if there and is_private(source(dst)) and finished(dst):
                if not copy.is_dir() or not _same_files(dst, copy):
                    copy.parent.mkdir(mode=0o700, exist_ok=True)
                    tmp = copy.with_name(f"{copy.name}.tmp-{os.getpid()}")
                    shutil.rmtree(tmp, ignore_errors=True)
                    shutil.copytree(dst, tmp, symlinks=True)
                    dirswap.replace_dir(tmp, copy)
            elif not there and _repo(source(copy)).lower() == _repo(mine).lower():
                _put(copy, dst)
                out.append(d.name)
        except (OSError, RuntimeError) as e:     # shutil.Error is an OSError; tried again on the next round
            print(f"note: {d.name}'s own recipe not kept in step with the store folder ({str(e)[:160]})",
                  file=sys.stderr)
    return out
