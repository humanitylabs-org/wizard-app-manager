"""wizard-health#42: a build of an app that is already here from the App Store runs as its own copy next to it.

Same scratch box as test_store_install_agent_builds.py: a real `wam new` app in the agent's folder, only the Runtipi
lifecycle calls stubbed.
"""
import json
import shutil
import subprocess
import time

import pytest
import yaml

from wam import agent_builds as ab, cli, recipe_dir, stock_recipe, store_install as si, store_selection as ss, wizardmd
from test_store_install_agent_builds import _call, _psel, _sel, _serve, _wait, box  # noqa: F401

COPY = "galaxy-calc-preview"


def _store_app(box, **manifest):  # noqa: F811
    d = box.root / "apps/wizardapps/galaxy-calc"
    d.mkdir(parents=True)
    (d / "wizard.md").write_text("---\n" + yaml.safe_dump(
        {"id": "galaxy-calc", "name": "Galaxy Calc", "type": "view", **manifest}) + "---\n\nStore\n")
    (d / ".wizard-source").write_text(json.dumps({"repo": "org/galaxy-calc", "source": "standard"}))
    box.installed.add("galaxy-calc")
    return {p.name: p.read_bytes() for p in d.iterdir()}


def _preview(box, **kw):  # noqa: F811
    return ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box, **kw)))


def test_the_preview_is_a_copy_and_the_store_app_is_untouched(box):  # noqa: F811
    before = _store_app(box)
    md = box.src / "wizard.md"
    md.write_text(md.read_text().replace("\nid: galaxy-calc\n", "\nid: galaxy-calc\nprovides: [calc]\n", 1))
    assert ab.describe(box.c, "galaxy-calc")["copy"] == {"id": COPY, "name": "Galaxy Calc (your build)",
                                                         "installed": False}
    _preview(box)
    assert [(k, a) for k, a, _ in box.calls] == [("install", COPY)]
    pv = ab.previews(box.c)
    assert list(pv) == [COPY] and pv[COPY]["of"] == "galaxy-calc" and pv[COPY]["session"] == "wizard_1_chat"
    d = box.root / "apps/wizardapps" / COPY
    w = wizardmd.front_matter((d / "wizard.md").read_text())
    assert (w["id"], w["name"]) == (COPY, "Galaxy Calc (your build)") and "provides" not in w
    assert json.loads((d / "config.json").read_text())["id"] == COPY
    services = yaml.safe_load((d / "docker-compose.yml").read_text())["services"]
    assert COPY in services and "galaxy-calc" not in services
    assert "\nname: galaxy-calc\n" not in (d / "SKILL.md").read_text()
    store = box.root / "apps/wizardapps/galaxy-calc"
    assert {p.name: p.read_bytes() for p in store.iterdir()} == before
    assert ab.describe(box.c, "galaxy-calc")["copy"]["preview"]["session"] == "wizard_1_chat"


def test_a_new_build_updates_the_copy_and_save_keeps_it(box, monkeypatch):  # noqa: F811
    _store_app(box)
    srv = _serve(box, monkeypatch)
    si._jobs.pop("galaxy-calc", None)
    try:
        assert _call(srv, "POST", "/galaxy-calc", _psel(box))[0] == 202
        assert _wait(srv, "galaxy-calc")["state"] == "installed"
        assert _call(srv, "POST", "/galaxy-calc", _psel(box))[1]["note"] == ab.CURRENT
        (box.src / "web/styles.css").write_text("/* v2 */\n")
        assert _call(srv, "POST", "/galaxy-calc", _psel(box))[0] == 202
        assert _wait(srv, "galaxy-calc")["state"] == "installed"
        assert [(k, a) for k, a, _ in box.calls] == [("install", COPY), ("update", COPY)]
        assert _call(srv, "POST", f"/_previews/{COPY}/save", {}) == (200, {"app": COPY, "state": "saved"})
    finally:
        srv.shutdown()
        si._jobs.pop("galaxy-calc", None)
    got = ab.describe(box.c, "galaxy-calc")["copy"]
    assert got["installed"]["sha256"] == _sel(box)["sha256"] and "preview" not in got
    with pytest.raises(ValueError, match="already in your Apps"):
        _preview(box)
    (box.src / "web/styles.css").write_text("/* v3 */\n")   # the link's Update changes the saved copy, not the Store app
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box, "update")))
    assert box.calls[-1][:2] == ("update", COPY)


@pytest.mark.parametrize("manifest", [{"system": True}, {"type": "agent"}])
def test_a_system_app_or_an_agent_gets_no_copy(box, manifest):  # noqa: F811
    _store_app(box, **manifest)
    assert "copy" not in ab.describe(box.c, "galaxy-calc")
    with pytest.raises(ValueError, match="already in your Apps"):
        _preview(box)
    assert not box.calls


def test_an_app_that_already_has_the_copys_id_is_never_replaced(box):  # noqa: F811
    _store_app(box)
    box.installed.add(COPY)
    assert "copy" not in ab.describe(box.c, "galaxy-calc")
    with pytest.raises(ValueError, match="already in your Apps"):
        _preview(box)
    assert not box.calls


def test_a_failed_copy_leaves_no_recipe(box, monkeypatch):  # noqa: F811
    _store_app(box)

    def no(*a, **k):
        raise SystemExit("no")
    monkeypatch.setattr(cli, "install", no)
    with pytest.raises(SystemExit):
        _preview(box)
    assert not (box.root / "repos/wizardapps/apps" / COPY).exists() and ab.previews(box.c) == {}


def test_services_named_after_the_app_follow_the_copy():
    doc = {"services": {
        "calc": {"image": "x/calc:1", "container_name": "calc", "depends_on": ["calc-db", "redis"],
                 "environment": {"DB": "postgres://u:p@calc-db:5432/calc", "SELF": "http://calc/x", "NAME": "calc",
                                 "DB_HOST": "calc-db", "UPSTREAM_HOST": "calc", "N": 3}},
        "calc-db": {"image": "pg", "network_mode": "service:calc"},
        "redis": {"image": "redis", "environment": ["DB_HOST=calc-db", "A"]}},
        "volumes": {"db": {"name": "calc-data"}}}
    got = ab._own_services(doc, "calc", "calc-preview")
    main = got["services"]["calc-preview"]
    assert set(got["services"]) == {"calc-preview", "calc-preview-db", "redis"}
    assert main["environment"] == {"DB": "postgres://u:p@calc-preview-db:5432/calc", "SELF": "http://calc-preview/x",
                                   "NAME": "calc", "DB_HOST": "calc-preview-db", "UPSTREAM_HOST": "calc-preview",
                                   "N": 3}
    assert main["image"] == "x/calc:1" and main["depends_on"] == ["calc-preview-db", "redis"]
    assert got["services"]["redis"]["environment"] == ["DB_HOST=calc-preview-db", "A"]
    assert "container_name" not in main and got["volumes"] == {"db": {}}
    assert got["services"]["calc-preview-db"]["network_mode"] == "service:calc-preview"


# --- stock Runtipi: the store folder is root's, and nothing finishes the recipe there ----------------------------

def test_on_stock_runtipi_the_recipe_goes_in_through_the_runtipi_container(box, monkeypatch):  # noqa: F811
    """repos/wizardapps is a git clone root made: every agent build ended in PermissionError there."""
    from wam import app_rename, stock_runtipi
    monkeypatch.setattr(stock_runtipi, "on", lambda home=None: True)
    monkeypatch.setattr(recipe_dir, "own", lambda dst: False)
    inside = []

    def as_root(script, *args, stdin=None, timeout=600):
        inside.append(args[0])
        assert args[0].startswith("/data/repos/")
        return subprocess.run(["sh", "-c", script, "_", str(box.root) + args[0].removeprefix("/data")],
                              input=stdin, capture_output=True)
    monkeypatch.setattr(app_rename, "_sh", as_root)
    (box.root / "repos/wizardapps/apps").mkdir(parents=True)
    _preview(box)
    _preview(box, session="wizard_2_chat")
    assert inside == ["/data/repos/wizardapps/apps/galaxy-calc"]
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    assert not list(recipe.parent.glob("*.wam-*"))
    assert json.loads((recipe / "config.json").read_text())["categories"] == ["utilities"]
    svc = next(iter(yaml.safe_load((recipe / "docker-compose.yml").read_text())["services"].values()))
    assert "${APP_DATA_DIR}/wizard:/wizard:ro" in svc["volumes"]
    assert svc["environment"]["WIZARD_GRANTS_FILE"] == "/wizard/grants.json"
    recipe_dir.remove(recipe)
    assert not recipe.exists()


def test_the_stock_recipe_does_what_the_app_manager_did(tmp_path):
    src = tmp_path / "app-data/.wizard-source/wizardapps/calc@abc"
    doc = {"services": {"calc": {"image": "x", "x-runtipi": {"is_main": True}, "ports": ["127.0.0.1:${APP_PORT:-9}:80"],
                                 "environment": ["A=1"],
                                 "volumes": ["${APP_SOURCE_DIR}/web:/app:ro", "db:/db", "${APP_DATA_DIR}/data:/data"]}},
           "volumes": {"db": None}}
    got = stock_recipe.compose(doc, tmp_path, src)
    svc = got["services"]["calc"]
    assert svc["volumes"] == ["${ROOT_FOLDER_HOST}/app-data/.wizard-source/wizardapps/calc@abc/web:/app:ro",
                              "${APP_DATA_DIR}/volumes/db:/db", "${APP_DATA_DIR}/data:/data",
                              *stock_recipe.GRANT_MOUNTS]
    assert svc["ports"] == ["127.0.0.1:${APP_PORT}:80"] and "volumes" not in got
    assert svc["environment"] == ["A=1", "WIZARD_GRANTS_FILE=/wizard/grants.json",
                                  "WIZARD_CONNECTION_REQUESTS=/wizard-requests/connections.json"]
    for bad in ({"db": {"external": True}}, {"db": {"name": "other"}}):
        with pytest.raises(stock_recipe.StockRecipeError):
            stock_recipe.compose({**doc, "volumes": bad}, tmp_path, src)
    doc["services"]["calc"]["volumes"] = ["/etc:/wizard"]
    with pytest.raises(stock_recipe.StockRecipeError, match="reserved"):
        stock_recipe.compose(doc, tmp_path, src)


def test_a_store_recipe_comes_back_when_the_build_does_not_install(box, monkeypatch):  # noqa: F811
    """On stock Runtipi repos/ holds the store's recipe of an app that is not installed."""
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    recipe.mkdir(parents=True)
    (recipe / "config.json").write_text('{"id": "galaxy-calc", "tipi_version": 7}')

    def no(*a, **k):
        raise SystemExit("no")
    monkeypatch.setattr(cli, "install", no)
    with pytest.raises(SystemExit):
        _preview(box)
    assert [p.name for p in recipe.iterdir()] == ["config.json"]
    assert json.loads((recipe / "config.json").read_text())["tipi_version"] == 7
    shutil.rmtree(recipe)


@pytest.mark.parametrize("operation", ["install", "update"])
def test_a_build_keeps_its_recipe_across_a_store_refresh(box, monkeypatch, operation):  # noqa: F811
    """#2013: stock Runtipi puts the store's recipe of the same id back while the build installs or updates."""
    from wam import stock_runtipi
    monkeypatch.setattr(stock_runtipi, "on", lambda home=None: True)
    monkeypatch.setattr(recipe_dir, "HOLD_SECONDS", 0.02)
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    head = box.root / "repos/wizardapps/.git/HEAD"
    head.parent.mkdir(parents=True)
    head.write_text("ref: refs/heads/stock\n")
    if operation == "update":
        ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
        (box.src / "web/styles.css").write_text("/* v2 */\n")
    name = "install" if operation == "install" else "app_update"
    lands = getattr(cli, name)

    def refreshed(*a, **k):
        mine = (recipe / "config.json").read_text()
        (recipe / "config.json").write_text('{"id": "galaxy-calc", "tipi_version": 7}')
        for _ in range(500):
            if (recipe / "config.json").is_file() and (recipe / "config.json").read_text() == mine:
                break
            time.sleep(0.02)
        return lands(*a, **k)
    monkeypatch.setattr(cli, name, refreshed)
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box, operation)))
    live = json.loads((box.root / "apps/wizardapps/galaxy-calc/config.json").read_text())
    assert live["name"] == "Galaxy Calc" and live["tipi_version"] != 7
