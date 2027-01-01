"""The owner's own apps come along when a box moves to stock Runtipi (#1922, wam/stock_private.py)."""
import json
import shutil
from pathlib import Path

import pytest
import yaml

from tests.test_stock_move import URL, _app, box  # noqa: F401
from wam import app_updates, private, stock_private as sp, stock_move as sm

LOCAL = {"source": "agent-build", "repo": "local/synth", "local": True}
REPO = {"source": "owner-private", "repo": "example/synth", "private": True}
MAIN = {"image": "x:1", "volumes": ["db:/db"], "ports": ["127.0.0.1:${APP_PORT:-9}:80"],
        "x-runtipi": {"is_main": True, "internal_port": 80}}


def _own(root: Path, fb, source, app_id="synth", status="running", compose=None, commit="a" * 40):
    d = root / "apps" / "wizardapps" / app_id
    _app(d, commit, 3, yaml.safe_dump(compose or {"services": {app_id: MAIN}, "volumes": {"db": {}}}))
    (d / "wizard.md").write_text(f"---\nid: {app_id}\ntype: view\n---\n# x\n")
    (d / "notes.sh").write_text("#!/bin/sh\n")
    (d / "notes.sh").chmod(0o700)
    (d / ".wizard-source").write_text(json.dumps(source)) if source else (d / ".wizard-source").unlink()
    fb.apps[app_id] = {"id": app_id, "store": "wizardapps", "version": 3, "status": status}
    return d


def _tree(d: Path) -> dict:
    return {str(p.relative_to(d)): (p.stat().st_mode, p.read_bytes() if p.is_file() else b"") for p in d.rglob("*")}


@pytest.mark.parametrize("source", [LOCAL, REPO, {**REPO, "source": "link"}])
@pytest.mark.parametrize("status", ["running", "stopped"])
def test_an_own_app_moves_to_stock_and_back(box, source, status):  # noqa: F811
    root, home, _, fb = box
    d = _own(root, fb, source, status=status)
    before, urls = _tree(d), dict(fb.apps["synth"])
    sm.to_stock(root, home, fb, URL, stamp="P1")
    restarted = []
    res = sm.finish(root, home, fb, restart=lambda ids: restarted.extend(ids) or {i: "recreated" for i in ids})
    assert "synth" in res["moved"] and not res["failed"]
    assert ("synth" in restarted) is (status == "running")
    assert fb.apps["synth"] == urls                                       # same app, store, version and state
    for folder in (d, root / "repos" / "wizardapps" / "apps" / "synth"):
        svc = yaml.safe_load((folder / "docker-compose.yml").read_text())["services"]["synth"]
        assert "${APP_DATA_DIR}/volumes/db:/db" in svc["volumes"] and svc["ports"] == ["127.0.0.1:${APP_PORT}:80"]
        assert json.loads((folder / "config.json").read_text())["tipi_version"] == 3
        assert json.loads((folder / ".wizard-source").read_text()) == source
    changed = {k for k, v in _tree(d).items() if before.get(k) != v}
    assert changed == {"docker-compose.yml", "config.json"}
    assert sm.finish(root, home, fb)["moved"] == []                       # a rerun does nothing more
    assert sp.keep_recipes(root, home) == [] and sp.kept(home, "synth").is_dir()
    sm.to_fork(root, home, fb)
    assert not (home / sp.KEPT).exists()
    assert _tree(d) == before and fb.apps["synth"] == urls


def _refused(box_, match):
    root, home, _, fb = box_
    before, apps = _tree(root), {k: dict(v) for k, v in fb.apps.items()}
    with pytest.raises(sm.MoveRefused, match=match):
        sm.to_stock(root, home, fb, URL, stamp="P2")
    assert _tree(root) == before and fb.apps == apps and fb.store_url == "https://apps.aiwizards.com"
    assert not (home / sm.STATE).exists() and not list(home.glob("stock-move-store-*"))


@pytest.mark.parametrize("source,why", [
    (None, "no record of where it came from"),
    ({"repo": "humanitylabs-org/synth"}, "a store app, from humanitylabs-org/synth"),
    ({"repo": "humanitylabs-org/synth", "private": True, "source": "standard"}, "a store app"),
    ({"repo": "humanitylabs-org/synth", "private": True}, "an old install from humanitylabs-org/synth"),
    ({"repo": "HumanityLabs-org/wizard-ux", "private": True, "source": "owner-private"}, "a store app"),
])
def test_a_store_app_or_an_unknown_one_still_refuses(box, source, why):  # noqa: F811
    _own(box[0], box[3], source)
    _refused(box, r"not in the stock Wizard store: synth \(.*" + why)


@pytest.mark.parametrize("compose,status,why", [
    ({"services": {"synth": {"build": "."}}}, "running", "builds its image"),
    ({"services": {"synth": {**MAIN, "volumes": ["${APP_SOURCE_DIR}:/src:ro"]}}}, "running", "source copy"),
    ({"services": {"synth": MAIN}, "volumes": {"db": {"external": True}}}, "running", "volume db"),
    ({"services": {"synth": MAIN}, "x-runtipi": {"overrides": [{"architecture": "arm64"}]}}, "running", "processor"),
    ({"services": {}}, "running", "no services"),
    (None, "updating", "it is updating right now"),
])
def test_an_own_app_stock_runtipi_cannot_run_refuses_before_any_change(box, compose, status, why):  # noqa: F811
    _own(box[0], box[3], LOCAL, compose=compose, status=status)
    _refused(box, r"can't come along: synth \(.*" + why)


def test_an_app_wizardos_installs_itself_is_a_missing_store_app_whatever_its_record(box):  # noqa: F811
    _own(box[0], box[3], {**REPO, "repo": "someone/troubleshooter"}, app_id="wizard-troubleshooter")
    _refused(box, r"not in the stock Wizard store: wizard-troubleshooter \(a store app")


OTHER = {"repo": "other/synth", "source": "stock-store"}
OURS = {"repo": "humanitylabs-org/synth", "source": "stock-store"}


@pytest.mark.parametrize("mine,why", [
    (LOCAL, r"its own app \(local/synth\)"),
    (REPO, r"its own app \(example/synth\)"),
    ({"repo": "example/synth", "private": True}, "an old install from example/synth"),
    (None, "no record of where it came from"),
    ({"repo": "example/synth"}, "from example/synth"),
])
def test_an_app_that_is_not_the_stores_app_of_that_id_is_never_replaced(box, mine, why):  # noqa: F811
    root, _, store, fb = box
    _own(root, fb, mine)
    _app(store / "apps" / "synth", "s1", 9, "someone else's\n", repo="other/synth")
    _refused(box, r"can't come along: synth \(.*" + why + ".*the stock store has an app by that name from other/synth")


@pytest.mark.parametrize("mine,theirs,same", [
    ({"repo": "Other/Synth", "private": True}, OTHER, True),              # an old record, the same repo
    ({**REPO, "repo": "other/synth"}, OTHER, True),                       # the owner's repo, published since
    ({"repo": "oscarhenrycollins/synth"}, OURS, True),                    # a store app that moved
    ({"repo": "oscarhenrycollins/synth", "private": True, "source": "standard"}, OURS, True),
    ({"repo": "oscarhenrycollins/synth", "private": True}, OURS, False),  # not an app WizardOS installs itself
    ({"repo": "jdefleur/synth", "private": True, "source": "owner-private"}, OURS, False),
    ({**LOCAL, "repo": "other/synth"}, OTHER, False),
])
def test_what_shows_that_an_installed_app_is_the_stores(mine, theirs, same):
    assert (sp.sort("synth", mine, theirs, "a", "b")[0] == "store") is same
    assert sp.sort("synth", {}, theirs, "a", "a")[0] == "store"           # the same commit


def test_a_default_that_moved_or_that_the_release_replaces_is_still_the_stores(monkeypatch):
    old = {"repo": "oscarhenrycollins/files", "private": True}
    monkeypatch.setattr(sp.slots, "system_apps", lambda: {"files"})
    assert sp.sort("files", old, {"repo": "humanitylabs-org/files"})[0] == "store"
    monkeypatch.setattr(sp.release_pins, "load", lambda: {"default_apps": {"x": {
        "app": "synth", "repo": "humanitylabs-org/synth", "replaces": ["Example/synth"]}}})
    assert sp.sort("synth", {"repo": "example/synth", "private": True}, OURS)[0] == "store"
    assert sp.sort("synth", {"repo": "example/synth", "private": True}, OTHER)[0] == "conflict"


def test_a_root_only_folder_is_read_through_runtipi(box):  # noqa: F811
    root, _, store, fb = box
    d = _own(root, fb, LOCAL)
    (d / ".wizard-source").rename(root / "src")
    apps = [a for a in sm.installed(fb) if a["id"] == "synth"]
    read = {"apps/wizardapps/synth/.wizard-source": (root / "src").read_text()}.get
    assert sm.plan(root, store, apps, read=read)["ok"] and not sm.plan(root, store, apps)["ok"]


def test_preflight_sorts_every_app_by_the_store_it_is_in_and_changes_nothing(box):  # noqa: F811
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    before = _tree(root)
    got = sm.preflight(root, home, fb, URL, "P3")
    assert got == {"ok": True, "reason": None, "in_stock_store": ["files", "hermes-agent", "notes"],
                   "private": ["synth"], "private_blocked": {}, "missing": {}, "other_stores": {"migrated": ["nextcloud"]}}
    _own(root, fb, None, app_id="odd")
    got = sm.preflight(root, home, fb, URL, "P3")
    assert not got["ok"] and list(got["missing"]) == ["odd"] and "odd" in got["reason"]
    (root / "apps" / "wizardapps" / "odd").rename(root / "odd")
    (root / "odd").rename(root / "apps" / "wizardapps" / "odd")
    assert {k: v for k, v in _tree(root).items() if "odd" not in k} == before
    assert not list(home.iterdir())


def test_a_move_that_fails_puts_the_own_app_back_exactly(box, monkeypatch):  # noqa: F811
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    _app(root / "repos" / "wizardapps" / "apps" / "synth", "a" * 40, 3, "fork copy\n")
    keep = {n: _tree(root / n) for n in ("apps", "repos", "app-data")}
    monkeypatch.setattr(sm, "strip_manager", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        sm.to_stock(root, home, fb, URL, stamp="P4")
    assert {n: _tree(root / n) for n in keep} == keep and fb.store_url == "https://apps.aiwizards.com"


def test_a_recipe_that_cannot_be_kept_stops_the_move_before_any_change(box, monkeypatch):  # noqa: F811
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    before = _tree(root)
    monkeypatch.setattr(sp.dirswap, "replace_dir", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        sm.to_stock(root, home, fb, URL, stamp="P13")
    assert _tree(root) == before and [p.name for p in home.iterdir()] == [f"{sp.KEPT}.lock"]


@pytest.mark.parametrize("left", ["synth.wam-old", None])
def test_a_finish_killed_between_its_renames_is_finished_by_the_next_run(box, left):  # noqa: F811
    root, home, _, fb = box
    d = _own(root, fb, LOCAL)
    sm.to_stock(root, home, fb, URL, stamp="P5")
    shutil.copytree(d, d.with_name("synth.wam-new"))
    (d.with_name("synth.wam-new") / "wizard.md").unlink()                 # a copy that was not finished
    if left:
        d.rename(d.with_name(left))
    assert not sm.finish(root, home, fb)["failed"]
    assert (d / "wizard.md").is_file() and "volumes/db" in (d / "docker-compose.yml").read_text()
    assert [p.name for p in d.parent.glob("synth*")] == ["synth"]


def test_a_store_downloaded_again_in_the_middle_of_the_move_loses_nothing(box):  # noqa: F811
    """Runtipi drops what was laid into its store after a failed pull; until `finish`, the installed folder still
    holds the App Manager's recipe, which would start the app on empty volumes."""
    root, home, _, fb = box
    d = _own(root, fb, LOCAL)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    sm.to_stock(root, home, fb, URL, stamp="P6")
    good = _tree(dst)
    shutil.rmtree(dst)
    assert sp.keep_recipes(root, home) == ["synth"] and _tree(dst) == good
    shutil.rmtree(dst)
    assert not sm.finish(root, home, fb)["failed"] and sp.finished(d)     # also with the store folder still gone


def test_a_finish_without_its_kept_recipe_says_so_and_leaves_the_app(box):  # noqa: F811
    root, home, _, fb = box
    before = _tree(_own(root, fb, LOCAL))
    sm.to_stock(root, home, fb, URL, stamp="P7")
    shutil.rmtree(home / sp.KEPT)
    got = sm.finish(root, home, fb)
    assert "no longer kept" in got["failed"]["synth"] and _tree(root / "apps" / "wizardapps" / "synth") == before


def test_the_kept_recipe_follows_updates_and_comes_back_when_the_store_lost_it(box):  # noqa: F811
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    sm.to_stock(root, home, fb, URL, stamp="P8")
    sm.finish(root, home, fb)
    (dst / "config.json").write_text('{"id": "synth", "tipi_version": 4}')    # the owner's agent staged a newer build
    newer = _tree(dst)
    assert sp.keep_recipes(root, home) == []
    (dst / ".wizard-source").write_text(json.dumps(OTHER))                # the store published another app by that name
    assert sp.keep_recipes(root, home) == ["synth"] and _tree(dst) == newer
    (dst / "docker-compose.yml").write_text("services: {synth: {image: x}}")  # not in stock's shape: never kept
    assert sp.keep_recipes(root, home) == []
    shutil.rmtree(dst)
    assert sp.keep_recipes(root, home) == ["synth"] and _tree(dst) == newer


def test_the_owners_switch_to_another_release_is_never_undone(box):  # noqa: F811
    """store_selection writes the chosen release's recipe, then waits for Runtipi to install it."""
    root, home, _, fb = box
    _own(root, fb, REPO)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    sm.to_stock(root, home, fb, URL, stamp="P10")
    sm.finish(root, home, fb)
    (dst / ".wizard-source").write_text('{"repo": "example/public", "private": true, "source": "standard"}')
    chosen = _tree(dst)
    assert sp.keep_recipes(root, home) == [] and _tree(dst) == chosen


def test_a_recipe_written_while_the_kept_one_is_staged_wins(box, monkeypatch):  # noqa: F811
    root, home, _, fb = box
    d = _own(root, fb, REPO)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    sm.to_stock(root, home, fb, URL, stamp="P11")
    shutil.rmtree(dst)
    real = sp.recipe_dir.staging
    monkeypatch.setattr(sp.recipe_dir, "staging", lambda x: shutil.copytree(d, x) and real(x))
    assert sp.keep_recipes(root, home) == [] and _tree(dst) == _tree(d)
    assert [x.name for x in dst.parent.glob("*synth*")] == ["synth"]


def test_rounds_at_the_same_time_and_an_uninstall_leave_whole_copies_or_none(box):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    sm.to_stock(root, home, fb, URL, stamp="P12")
    sm.finish(root, home, fb)
    good = _tree(dst)
    for _ in range(5):
        shutil.rmtree(dst)
        with ThreadPoolExecutor(8) as pool:
            got = [x for r in pool.map(lambda _: sp.keep_recipes(root, home), range(8)) for x in r]
        assert got == ["synth"] and _tree(dst) == good == _tree(sp.kept(home, "synth"))
    sp.forget(home, f"../{sp.KEPT}")
    assert sp.kept(home, "synth").is_dir()
    sp.forget(home, "synth")
    assert not list((home / sp.KEPT).iterdir())


def test_a_pin_the_recipe_came_with_is_not_written_again(tmp_path):
    from wam import store_selection
    pin = {"repo": "example/synth", "commit": "a" * 40}
    store_selection._pin(tmp_path, pin)
    f = tmp_path / ".wizard-selection"
    assert json.loads(f.read_text()) == pin
    f.chmod(0o444)
    store_selection._pin(tmp_path, pin)                                   # root's file on stock Runtipi
    assert json.loads(f.read_text()) == pin


def test_an_update_run_puts_it_back_before_it_asks_runtipi(box):  # noqa: F811
    from types import SimpleNamespace
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    sm.to_stock(root, home, fb, URL, stamp="P9")
    shutil.rmtree(dst)
    c = SimpleNamespace(runtipi_root=root, home=home)
    seen = []
    rt = SimpleNamespace(installed=lambda: seen.append(dst.is_dir()) or [])
    app_updates._installed_unpinned(c, rt)
    (home / "stock-runtipi.json").write_text('{"on": true}')
    app_updates._installed_unpinned(c, rt)
    assert seen == [False, True]                                          # the App Manager box: nothing written


@pytest.mark.parametrize("stock", [True, False])
def test_a_private_repos_new_version_is_written_for_the_runtipi_this_box_runs(box, monkeypatch, stock):  # noqa: F811
    """After the move, the raw recipe would start the app on empty Docker volumes."""
    from types import SimpleNamespace
    root, home, _, fb = box
    _own(root, fb, REPO)
    sp.recipe_dir.replace(_own(root, fb, REPO, app_id="copy"), root / "repos/wizardapps/apps/synth")

    def fetch(repo, commit, dest, tok):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "wizard.md").write_text(
            "---\nid: synth\nname: S\ntype: view\nruntime: {config: c.json, compose: d.yml}\n---\n# S\n")
        (dest / "c.json").write_text('{"id": "synth", "tipi_version": 3}')
        (dest / "d.yml").write_text(yaml.safe_dump({"services": {"synth": MAIN}, "volumes": {"db": {}}}))
    for name, fn in {"fetch": fetch, "token": lambda: "t", "head_commit": lambda *a: "b" * 40, "pull": lambda *a: None}.items():
        monkeypatch.setattr(private, name, fn)
    if stock:
        (home / "stock-runtipi.json").write_text('{"on": true}')
    row = {"app": {"appName": "synth", "appStoreSlug": "wizardapps", "status": "running"}}
    got = app_updates.refresh_private(SimpleNamespace(runtipi_root=root, home=home), [row], managed=set())
    assert got[0].get("to") == "b" * 12, got
    doc = yaml.safe_load((root / "repos/wizardapps/apps/synth/docker-compose.yml").read_text())
    assert ("volumes" in doc) is not stock
    assert ("${APP_DATA_DIR}/volumes/db:/db" in doc["services"]["synth"]["volumes"]) is stock
