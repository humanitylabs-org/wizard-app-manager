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
    if source:
        (d / ".wizard-source").write_text(json.dumps(source))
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
    sm.to_fork(root, home, fb)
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


def test_an_own_app_with_the_id_of_a_store_app_is_never_replaced(box):  # noqa: F811
    root, _, store, fb = box
    _own(root, fb, LOCAL)
    _app(store / "apps" / "synth", "s1", 9, "someone else's\n")
    (store / "apps" / "synth" / ".wizard-source").write_text('{"repo": "other/synth"}')
    _refused(box, "the stock store has another one")
    assert sp.collision(REPO, {"repo": "Example/synth"}) is None          # published later by the same owner
    assert sp.collision(REPO, {"repo": "other/synth"})
    assert sp.collision({"repo": "a/x"}, {"repo": "b/x"}) is None         # a store app: as before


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


def test_a_recipe_the_store_folder_lost_comes_back(box):  # noqa: F811
    root, _, _, fb = box
    d = _own(root, fb, LOCAL)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
    assert sp.keep_recipes(root) == ["synth"] and _tree(dst) == _tree(d)
    (dst / "config.json").write_text('{"tipi_version": 4}')               # the owner's agent staged a newer build
    assert sp.keep_recipes(root) == []
    (dst / ".wizard-source").write_text('{"repo": "other/synth"}')        # the store published another app by that name
    assert sp.keep_recipes(root) == ["synth"] and _tree(dst) == _tree(d)


def test_an_update_run_puts_it_back_before_it_asks_runtipi(box, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    root, home, _, fb = box
    _own(root, fb, LOCAL)
    dst = root / "repos" / "wizardapps" / "apps" / "synth"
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
