"""#997: an app the owner's agent built on this box installs with one owner tap (on for everyone).

The Store selection `{"source": "build", "build": <id>, "sha256": <hash>, "operation": "install"|"update"}` is resolved
server-side from the agents' own dev folders, snapshotted and checked; tests here use a scratch Runtipi root with a
real `wam new` app in the agent's data folder and stub only the Runtipi lifecycle calls.
"""
import json
import os
import shutil
import threading
from types import SimpleNamespace

import pytest

from wam import agent_builds as ab, app_updates as au, builder, cli, store_install as si, store_selection as ss

DEV = ab.DEVS[0]


def _dev(root, agent="hermes-agent"):
    p = root / "app-data" / "wizardapps" / agent
    for part in DEV:
        p = p / part
    return p


def _agent(root, agent="hermes-agent", wizard_type=None):
    a = root / "apps" / "wizardapps" / agent
    a.mkdir(parents=True, exist_ok=True)
    (a / "config.json").write_text(json.dumps({"id": agent, **({"wizard_type": wizard_type} if wizard_type else {})}))
    d = _dev(root, agent)
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "rt"
    home = tmp_path / "home"
    home.mkdir()
    dev = _agent(root)
    src = builder.new_app("galaxy-calc", dev, "plus/minus calculator", name="Galaxy Calc")
    installed = set()
    calls = []
    c = SimpleNamespace(home=home, runtipi_root=root, index="https://index.test", runtipi=lambda: None)
    monkeypatch.setattr(ab, "_pullable", lambda compose: [])
    monkeypatch.setattr(cli, "installed_ids", lambda rt: set(installed))

    def lifecycle(kind):
        def run(c_, app, **kw):
            calls.append((kind, app, kw))
            shutil.copytree(root / "repos/wizardapps/apps" / app, root / "apps/wizardapps" / app, dirs_exist_ok=True)
            installed.add(app)
            return {"status": "running"}
        return run
    monkeypatch.setattr(cli, "install", lifecycle("install"))
    monkeypatch.setattr(cli, "app_update", lifecycle("update"))
    monkeypatch.setattr(cli, "write_registry", lambda c_: None)
    monkeypatch.setattr(au, "store_update", lambda c_, app, update, **kw: update())
    return SimpleNamespace(c=c, root=root, dev=dev, src=src, installed=installed, calls=calls)


def _sel(box, operation="install", sha=None):
    return {"source": "build", "build": "galaxy-calc", "sha256": sha or builder.source_hash(box.src),
            "operation": operation}


def test_a_failed_install_keeps_its_own_error_when_runtipi_does_not_answer(box, monkeypatch, capsys):   # #1987
    def install(*a, **k):
        monkeypatch.setattr(cli, "installed_ids", lambda rt: (_ for _ in ()).throw(RuntimeError("-> 429")))
        raise SystemExit("no such image")
    monkeypatch.setattr(cli, "install", install)
    with pytest.raises(SystemExit, match="no such image"):
        ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    assert "did not say whether galaxy-calc is installed" in capsys.readouterr().err


def test_install_writes_the_snapshot_as_an_agent_build_and_runs_the_normal_install(box):
    sel = ss.resolve(box.c, "galaxy-calc", _sel(box))
    assert sel["repo"] == "local/galaxy-calc" and sel["commit"] == sel["sha256"][:40]
    res = ss.execute(box.c, "galaxy-calc", sel)
    assert res["status"] == "running"
    kind, app, kw = box.calls[0]
    assert (kind, app) == ("install", "galaxy-calc") and kw["_record"]["agent"] == "hermes-agent"
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    src = json.loads((recipe / ".wizard-source").read_text())
    assert src["source"] == "agent-build" and src["agent"] == "hermes-agent" and src["sha256"] == sel["sha256"]
    assert json.loads((recipe / ".wizard-selection").read_text()) == {"repo": "local/galaxy-calc",
                                                                      "commit": sel["sha256"][:40]}
    assert (recipe / "docker-compose.yml").is_file() and (recipe / "SKILL.md").is_file()
    # Remove app knows this identity (no GitHub repo): source `local`
    from wam import store_remove
    assert store_remove.identity(box.c, "galaxy-calc") == {"repo": "local/galaxy-calc",
                                                           "commit": sel["sha256"][:40], "source": "local"}


def test_a_file_changed_after_the_link_is_refused_and_nothing_is_installed(box):
    sel = ss.resolve(box.c, "galaxy-calc", _sel(box))
    (box.src / "web" / "styles.css").write_text((box.src / "web" / "styles.css").read_text() + "\n/* later */\n")
    with pytest.raises(ab.BuildError) as e:
        ab.precheck(box.c, sel)
    assert e.value.code == 409 and str(e.value) == ab.CHANGED
    with pytest.raises(ab.BuildError, match="The app changed since"):
        ss.execute(box.c, "galaxy-calc", sel)
    assert not (box.root / "repos/wizardapps/apps/galaxy-calc").exists() and not box.calls


@pytest.mark.parametrize("edit,reason", [
    (lambda svc: svc.update(network_mode="host"), "host"),
    (lambda svc: svc["volumes"].append("/etc:/host-etc"), "/etc"),
])
def test_host_access_is_refused_with_the_checks_reason(box, edit, reason):
    import yaml
    comp = box.src / "runtipi/docker-compose.yml"
    doc = yaml.safe_load(comp.read_text())
    edit(doc["services"]["galaxy-calc"])
    comp.write_text(yaml.safe_dump(doc, sort_keys=False))
    sel = ss.resolve(box.c, "galaxy-calc", _sel(box))
    with pytest.raises(ab.BuildError) as e:
        ab.precheck(box.c, sel)
    assert e.value.code == 422 and reason in str(e.value)
    with pytest.raises(ab.BuildError):
        ss.execute(box.c, "galaxy-calc", sel)
    assert not box.calls


def test_a_build_section_is_refused(box):
    import yaml
    comp = box.src / "runtipi/docker-compose.yml"
    doc = yaml.safe_load(comp.read_text())
    doc["services"]["galaxy-calc"]["build"] = "app"
    comp.write_text(yaml.safe_dump(doc, sort_keys=False))
    with pytest.raises(ab.BuildError, match="build:"):
        ab.precheck(box.c, ss.resolve(box.c, "galaxy-calc", _sel(box)))


def test_the_folder_is_found_by_id_only_never_a_symlink_or_two_agents(box, tmp_path):
    for bad in ("../galaxy-calc", "galaxy-calc/..", "/etc"):
        with pytest.raises(ValueError):
            ss.resolve(box.c, "galaxy-calc", {**_sel(box), "build": bad})
    with pytest.raises(ValueError, match="differ"):
        ss.resolve(box.c, "galaxy-calc", {**_sel(box), "build": "other-app"})
    with pytest.raises(ValueError):
        ss.resolve(box.c, "galaxy-calc", {**_sel(box), "path": "/tmp/x"})
    # a symlinked build folder in an agent's dev folder is refused
    outside = tmp_path / "outside" / "evil-app"
    shutil.copytree(box.src, outside)
    os.symlink(outside, box.dev / "evil-app")
    with pytest.raises(ab.BuildError, match="link"):
        ab.find(box.c, "evil-app")
    # a symlinked dev folder (an agent pointing the App Manager elsewhere) is not searched at all
    other = box.root / "app-data/wizardapps/other-agent/data/home/.wizard-os"
    other.mkdir(parents=True)
    os.symlink(tmp_path / "outside", other / "dev")
    a = box.root / "apps/wizardapps/other-agent"
    a.mkdir(parents=True)
    (a / "config.json").write_text(json.dumps({"wizard_type": "agent"}))
    with pytest.raises(ab.BuildError) as e:
        ab.find(box.c, "evil-app")
    assert "other-agent" not in str(e.value)
    # the same id in two agents: say which
    second = _agent(box.root, "second-agent", wizard_type="agent")
    shutil.copytree(box.src, second / "galaxy-calc")
    with pytest.raises(ab.BuildError) as e:
        ab.find(box.c, "galaxy-calc")
    assert e.value.code == 409 and "hermes-agent" in str(e.value) and "second-agent" in str(e.value)
    shutil.rmtree(second / "galaxy-calc")
    # an app that is not an agent is never searched
    (a / "config.json").write_text(json.dumps({"wizard_type": "service"}))
    assert "other-agent" not in ab.agents(box.c)


def test_a_build_under_the_agents_data_home_is_found_too(box):
    # a shell whose HOME is the engine's /opt/data writes to data/.wizard-os/dev
    other = box.root / "app-data/wizardapps/hermes-agent" / ab.DEVS[1][0]
    for part in ab.DEVS[1][1:]:
        other = other / part
    other.mkdir(parents=True)
    shutil.move(str(box.src), other / "galaxy-calc")
    assert ab.find(box.c, "galaxy-calc") == ("hermes-agent", other / "galaxy-calc")
    shutil.copytree(other / "galaxy-calc", box.dev / "galaxy-calc")
    with pytest.raises(ab.BuildError, match="Two copies"):
        ab.find(box.c, "galaxy-calc")


def test_markers_make_the_dev_folder_of_a_fresh_agent(box):
    fresh = box.root / "app-data/wizardapps/fresh-agent/data/home"
    fresh.mkdir(parents=True)
    a = box.root / "apps/wizardapps/fresh-agent"
    a.mkdir(parents=True)
    (a / "config.json").write_text(json.dumps({"wizard_type": "agent"}))
    box.c.home.joinpath("links.json").write_text("{}")
    ab.sync_markers(box.c)
    assert json.loads((fresh / ".wizard-os/dev" / ab.MARKER).read_text())["on"] is True
    assert ab.sync_markers(box.c) == []   # nothing changed: nothing rewritten


def test_update_replaces_only_the_recipe_and_the_same_build_is_already_current(box):
    first = ss.resolve(box.c, "galaxy-calc", _sel(box))
    ss.execute(box.c, "galaxy-calc", first)
    data = box.root / "app-data/wizardapps/galaxy-calc/data"
    data.mkdir(parents=True)
    (data / "last-sum.json").write_text('{"sum": 42}')
    assert ab.current(box.c, {**first, "operation": "update"})
    assert ss.execute(box.c, "galaxy-calc", {**first, "operation": "update"})["note"] == ab.CURRENT
    styles = box.src / "web" / "styles.css"
    styles.write_text(styles.read_text() + "\n.wz-app { color: var(--wz-accent); }\n")
    second = ss.resolve(box.c, "galaxy-calc", _sel(box, "update"))
    assert second["sha256"] != first["sha256"] and not ab.current(box.c, second)
    tipi_before = json.loads((box.root / "repos/wizardapps/apps/galaxy-calc/config.json").read_text())["tipi_version"]
    res = ss.execute(box.c, "galaxy-calc", second)
    assert res["status"] == "running" and box.calls[-1][0] == "update"
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    assert json.loads((recipe / ".wizard-source").read_text())["sha256"] == second["sha256"]
    assert json.loads((recipe / "config.json").read_text())["tipi_version"] == tipi_before + 1   # Runtipi sees it
    assert (data / "last-sum.json").read_text() == '{"sum": 42}'   # the app's data is never touched


def test_a_failed_update_check_puts_the_old_recipe_back(box, monkeypatch):
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    old = json.loads((recipe / ".wizard-source").read_text())["sha256"]
    styles = box.src / "web" / "styles.css"
    styles.write_text(styles.read_text() + "\n/* v2 */\n")
    monkeypatch.setattr(au, "store_update", lambda c_, app, update, **kw: {"status": "running", "error": "kept v1"})
    res = ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box, "update")))
    assert res["error"] == "kept v1"
    assert json.loads((recipe / ".wizard-source").read_text())["sha256"] == old


def test_an_update_fills_new_settings_and_an_owner_only_one_puts_the_old_recipe_back(box, monkeypatch):
    # #1655: the same settings step as the hourly run; a setting only the owner can give changes nothing
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    recipe = box.root / "repos/wizardapps/apps/galaxy-calc"
    old = json.loads((recipe / ".wizard-source").read_text())["sha256"]
    asked = []
    monkeypatch.setattr(au, "reconcile_settings", lambda c_, rt, app: asked.append(app) or ["API_KEY (API key: )"])

    def update(c_, app, settings=None, **kw):
        if missing := settings("rt", f"{app}:wizardapps"):
            raise SystemExit("the new version needs " + "; ".join(missing))
        return {"status": "running"}
    monkeypatch.setattr(cli, "app_update", update)
    styles = box.src / "web" / "styles.css"
    styles.write_text(styles.read_text() + "\n/* v2 */\n")
    with pytest.raises(SystemExit, match="needs API_KEY"):
        ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box, "update")))
    assert asked == ["galaxy-calc"]
    assert json.loads((recipe / ".wizard-source").read_text())["sha256"] == old


def test_an_update_never_replaces_a_store_app(box):
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    live = box.root / "apps/wizardapps/galaxy-calc/.wizard-source"
    live.write_text(json.dumps({"repo": "org/galaxy-calc", "source": "standard"}))
    with pytest.raises(ValueError, match="not from your agent"):
        ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box, "update")))


def test_the_sheet_read_names_the_app_and_its_installed_state(box):
    got = ab.describe(box.c, "galaxy-calc")
    assert {k: got[k] for k in ("id", "name", "check", "installed", "agent")} == {
        "id": "galaxy-calc", "name": "Galaxy Calc", "check": "ok", "installed": False, "agent": "hermes-agent"}
    assert got["sha256"] == builder.source_hash(box.src) and got["summary"] and got["version"]
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    assert ab.describe(box.c, "galaxy-calc")["installed"] == {"sha256": got["sha256"], "version": got["version"]}


def test_app_updates_skip_agent_builds_as_built_on_this_wizard(box):
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    rows = [{"app": {"appName": "galaxy-calc", "version": 1, "status": "running", "appStoreSlug": "wizardapps"},
             "metadata": {"latestVersion": 1}}]
    got = au.candidates(rows, store="wizardapps", runtipi_root=box.root, home=box.c.home, release_managed=set())
    assert [(r["id"], r["skip"], r.get("note")) for r in got] == [("galaxy-calc", "built-here", "Built on this Wizard")]


# --- the Store route --------------------------------------------------------------------------------------------

def _serve(box, monkeypatch):
    from http.server import ThreadingHTTPServer
    (box.c.home / "links.json").write_text(json.dumps({"host": "box.example.ts.net"}))
    monkeypatch.setattr(cli.alongside, "load", lambda home: {})
    monkeypatch.setattr(si, "peer_uid", lambda port: 0)
    monkeypatch.setattr(si, "owner_login", lambda: "owner@test")
    monkeypatch.setattr(si, "own_ips", lambda: {"192.0.2.1"})
    monkeypatch.setattr(si, "served_origins", lambda host: {"https://box.example.ts.net:8444"})
    monkeypatch.setattr(cli.StoreHandler, "cfg", box.c, raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cli.StoreHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


HEAD = {"X-Forwarded-For": "192.0.2.9", "Tailscale-User-Login": "owner@test", "Origin": "https://box.example.ts.net:8444",
        "X-Wizard-Store": "1", "Content-Type": "application/json"}


def _call(srv, method, path, body=None, headers=None):
    import http.client
    h = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
    data = json.dumps(body).encode() if body is not None else None
    h.request(method, path, data, {**HEAD, **(headers or {}), **({"Content-Length": str(len(data))} if data else {})})
    r = h.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def _wait(srv, app):
    import time
    for _ in range(100):
        code, job = _call(srv, "GET", f"/{app}")
        if job.get("state") != "installing":
            return job
        time.sleep(0.05)
    raise AssertionError("job never finished")


def test_route_installs_refuses_changed_links_and_answers_already_current(box, monkeypatch):
    srv = _serve(box, monkeypatch)
    si._jobs.pop("galaxy-calc", None)
    try:
        code, got = _call(srv, "GET", "/_builds/galaxy-calc")
        assert code == 200 and got["name"] == "Galaxy Calc" and got["installed"] is False
        code, job = _call(srv, "POST", "/galaxy-calc", _sel(box))
        assert code == 202 and job["state"] == "installing"
        assert _wait(srv, "galaxy-calc")["state"] == "installed"
        code, got = _call(srv, "POST", "/galaxy-calc", _sel(box, "update"))
        assert (code, got["note"]) == (200, "already current")
        (box.src / "web" / "styles.css").write_text("/* a colour change: a new link */\n")
        stale = _sel(box, "update")
        (box.src / "web" / "styles.css").write_text("/* changed after that link */\n")
        code, got = _call(srv, "POST", "/galaxy-calc", stale)
        assert code == 409 and got["error"] == ab.CHANGED
        assert [k for k, *_ in box.calls] == ["install"]
    finally:
        srv.shutdown()
        si._jobs.pop("galaxy-calc", None)


def test_route_refuses_a_request_from_the_box_itself(box, monkeypatch):
    srv = _serve(box, monkeypatch)
    try:
        for hop in ("192.0.2.1", "127.0.0.1"):   # an app container or the agent reaches Serve from the box
            code, got = _call(srv, "POST", "/galaxy-calc", _sel(box), {"X-Forwarded-For": hop})
            assert code == 403 and got["error"] == si.FROM_BOX
        assert not box.calls
    finally:
        srv.shutdown()


def test_no_switch_left(box, monkeypatch):
    """#997 switch-default: the build selection and the _builds read work with no switch to read."""
    from wam import feature_switches
    assert not hasattr(ab, "switch_on") and not hasattr(ab, "SWITCH")
    monkeypatch.setattr(feature_switches, "is_on", lambda *a, **k: pytest.fail("no switch is read"))
    srv = _serve(box, monkeypatch)
    try:
        code, got = _call(srv, "GET", "/_builds/galaxy-calc")
        assert code == 200 and got["name"] == "Galaxy Calc"
    finally:
        srv.shutdown()
    assert ss.resolve(box.c, "galaxy-calc", _sel(box))


# --- the agent's side: wam build-link ----------------------------------------------------------------------------

def test_build_link_prints_the_install_link(box, monkeypatch):
    os_home = box.dev.parent
    sha = builder.source_hash(box.src)
    # before the box wrote its marker: still a link, path-only
    assert not hasattr(builder, "OFF_STEP")
    early = builder.build_link(box.src, os_home, env={})
    assert early["link"] == f"/wizard-os-home/?view=install&build=galaxy-calc&sha256={sha}" and "do" not in early
    # the box writes the marker (wam serve's watch) with the shell's origin; previews are on for everyone, so the
    # link now says preview (humanitylabs-org/wizard-ux#2410)
    monkeypatch.setattr(ab, "shell_origin", lambda c: "https://box.example.ts.net:8444")
    assert ab.sync_markers(box.c) == [str(box.dev)]
    on = builder.build_link(box.src, os_home, env={})
    assert on["link"] == f"https://box.example.ts.net:8444/wizard-os-home/?view=install&build=galaxy-calc&sha256={sha}"
    assert on["say"].endswith(builder.PREVIEW_TAP) and "as a preview" in builder.PREVIEW_TAP
    assert "as a preview" in on["note"]
    assert builder.build_link(box.src, os_home, env={"WIZARD_SHELL_ORIGIN": "https://other.example.ts.net"})[
        "link"].startswith("https://other.example.ts.net/wizard-os-home/?view=install&build=galaxy-calc&sha256=")
    # the link's selection installs exactly that build
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box, sha=sha)))


def test_build_link_without_a_known_origin_is_path_only(box, monkeypatch):
    monkeypatch.setattr(ab, "shell_origin", lambda c: "")
    ab.sync_markers(box.c)
    assert builder.build_link(box.src, box.dev.parent, env={})["link"].startswith(
        "/wizard-os-home/?view=install&build=galaxy-calc&sha256=")


def test_build_link_refuses_a_source_the_box_cannot_find(box, tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "shell_origin", lambda c: "")
    ab.sync_markers(box.c)
    elsewhere = tmp_path / "elsewhere" / "galaxy-calc"
    shutil.copytree(box.src, elsewhere)
    with pytest.raises(ValueError, match="finds builds only in"):
        builder.build_link(elsewhere, box.dev.parent, env={})


def test_feature_switch_read_says_the_box_supports_install_links(monkeypatch, tmp_path):
    from wam import feature_switches as fs

    class Pages:
        def get(self):
            return {"version": 1, "tweaks": {}}, 1
    monkeypatch.setattr(fs, "_channel", lambda home: "latest")
    monkeypatch.setattr(fs, "catalog", lambda home, fetch: [])
    assert fs.listing(tmp_path, pages=Pages(), app_rows=([], []))["install_agent_builds"] is True


def test_gateway_listener_allows_only_the_read(monkeypatch):
    assert si.gateway_path_ok("_builds/galaxy-calc") and not si.gateway_path_ok("_builds/../x")
    assert not si.gateway_path_ok("_builds/galaxy-calc/x")


def test_build_link_runs_in_the_stock_agent_container():
    # the agent's container has no box wam: bundle_delegate stops box commands there, never this one
    from wam import bundle_delegate as bd
    assert "build-link" in bd.BUILDER_COMMANDS and "build-link" in bd.CONTAINER_OK


# --- previews (Jan, 26 Nov 2026): the build runs beside its chat, out of Apps, until the owner saves it ----------
# on for everyone (humanitylabs-org/wizard-ux#2410)

def _psel(box, session="wizard_1_chat", sha=None):
    return {**_sel(box, "preview", sha), "session": session}


@pytest.fixture
def previews(box):
    """Previews are on for everyone now (humanitylabs-org/wizard-ux#2410); kept as an alias so the tests below
    read as they did when the switch still needed turning on."""
    return box


def test_build_link_says_preview(box):
    assert ab.sync_markers(box.c) == [str(box.dev)]
    assert json.loads((box.dev / ab.MARKER).read_text())["previews"] is True
    got = builder.build_link(box.src, box.dev.parent, env={})
    assert got["say"].endswith(builder.PREVIEW_TAP) and "as a preview" in builder.PREVIEW_TAP
    assert "as a preview" in got["note"]


def test_the_previews_routes_list_and_save(previews, monkeypatch):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    srv = _serve(box, monkeypatch)
    try:
        code, got = _call(srv, "GET", "/_previews")
        assert code == 200 and got["previews"]["galaxy-calc"]["session"] == "wizard_1_chat"
        assert _call(srv, "POST", "/_previews/galaxy-calc/save", {}) == (200, {"app": "galaxy-calc", "state": "saved"})
        assert _call(srv, "POST", "/_previews/galaxy-calc/save", {})[0] == 404
        assert _call(srv, "POST", "/_previews/..%2Fx/save", {})[0] == 404
    finally:
        srv.shutdown()
    assert ab.previews(box.c) == {} and "galaxy-calc" in box.installed


def test_a_preview_installs_and_is_marked_with_its_chat_until_saved(previews):
    box = previews
    sel = ss.resolve(box.c, "galaxy-calc", _psel(box))
    assert sel["session"] == "wizard_1_chat"
    assert ss.execute(box.c, "galaxy-calc", sel)["status"] == "running"
    assert [k for k, _, _ in box.calls] == ["install"]
    pv = ab.previews(box.c)
    assert pv["galaxy-calc"]["session"] == "wizard_1_chat" and pv["galaxy-calc"]["sha256"] == sel["sha256"]
    assert ab.describe(box.c, "galaxy-calc")["preview"]["session"] == "wizard_1_chat"
    assert ab.save_preview(box.c, "galaxy-calc") == {"app": "galaxy-calc", "state": "saved"}
    assert ab.previews(box.c) == {} and "galaxy-calc" in box.installed   # same install, data untouched


def test_a_changed_build_updates_the_preview_in_place(previews):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    (box.src / "web" / "styles.css").write_text((box.src / "web" / "styles.css").read_text() + "\n/* v2 */\n")
    sel2 = ss.resolve(box.c, "galaxy-calc", _psel(box))
    ss.execute(box.c, "galaxy-calc", sel2)
    assert [k for k, _, _ in box.calls] == ["install", "update"]
    assert ab.previews(box.c)["galaxy-calc"]["sha256"] == sel2["sha256"]


def test_a_preview_never_replaces_a_saved_app(previews):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))
    (box.src / "web" / "styles.css").write_text((box.src / "web" / "styles.css").read_text() + "\n/* v2 */\n")
    with pytest.raises(ValueError, match="already in your Apps"):
        ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    assert ab.previews(box.c) == {}


@pytest.mark.parametrize("body", [
    {"session": "x y"},                       # not a chat id
    {"session": ""},
])
def test_a_preview_needs_a_valid_chat(previews, body):
    box = previews
    with pytest.raises(ValueError):
        ss.resolve(box.c, "galaxy-calc", {**_psel(box), **body})
    with pytest.raises(ValueError):           # a session only belongs to a preview
        ss.resolve(box.c, "galaxy-calc", {**_sel(box), "session": "wizard_1_chat"})


def test_saving_something_that_is_not_a_preview_is_refused(previews):
    box = previews
    with pytest.raises(ab.BuildError) as e:
        ab.save_preview(box.c, "galaxy-calc")
    assert e.value.code == 404


# --- wizard-ux#2310: the gateway admits the preview routes; a removed preview leaves no marker -------------------

def test_gateway_admits_only_the_two_preview_routes():
    assert si.gateway_path_ok("_previews") and si.gateway_path_ok("/_previews/")
    assert si.gateway_path_ok("_previews/galaxy-calc/save")
    for bad in ("_previews/galaxy-calc", "_previews/galaxy-calc/save/x", "_previews/../x/save", "_previews/Bad_ID/save",
                "_previews/galaxy-calc/remove", "_previewsX", "_previews//save"):
        assert not si.gateway_path_ok(bad), bad


def _gateway_serve(box, monkeypatch):
    from http.server import ThreadingHTTPServer
    proof = "p" * 48
    box.c.home.chmod(0o755)   # the proof is read only from a home nobody else can write
    f = box.c.home / si.GATEWAY_PROOF_FILE
    f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f.write_text(proof + "\n")
    f.chmod(0o600)
    (box.c.home / "settings.json").write_text(json.dumps({"network": {"base_url": "https://box.example.ts.net:8444"}}))
    monkeypatch.setattr(cli.alongside, "load", lambda home: {})
    monkeypatch.setattr(si, "owner_login", lambda: "owner@test")
    monkeypatch.setattr(si, "own_ips", lambda: {"192.0.2.1"})
    monkeypatch.setattr(si, "peer_uid", lambda *a: pytest.fail("the gateway listener never uses the peer gate"))
    monkeypatch.setattr(cli.GatewayStoreHandler, "cfg", box.c, raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cli.GatewayStoreHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, {"X-Wizard-Store-Proof": proof}


def test_the_previews_routes_answer_through_the_gateway_listener(previews, monkeypatch):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    srv, proof = _gateway_serve(box, monkeypatch)
    try:
        code, got = _call(srv, "GET", "/_previews", headers=proof)
        assert code == 200 and got["previews"]["galaxy-calc"]["session"] == "wizard_1_chat"
        assert _call(srv, "POST", "/_previews/galaxy-calc/save", {}, headers=proof) == (200, {"app": "galaxy-calc", "state": "saved"})
        assert _call(srv, "GET", "/_previews", headers=proof) == (200, {"previews": {}})
        assert _call(srv, "GET", "/_previews")[0] == 403                     # no gateway proof: refused as before
        assert _call(srv, "POST", "/_previews/galaxy-calc/x", {}, headers=proof)[0] == 404
    finally:
        srv.shutdown()
    assert "galaxy-calc" in box.installed


def _remove_by_hand(box, app="galaxy-calc"):
    """Runtipi (or its own UI) removed the app: no installed copy left, the App Manager never asked."""
    box.installed.discard(app)
    shutil.rmtree(box.root / "apps" / "wizardapps" / app, ignore_errors=True)


def test_a_store_install_after_a_removed_preview_is_not_a_preview(previews):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    assert "galaxy-calc" in ab.previews(box.c)
    _remove_by_hand(box)
    # the same app id comes back from the Store: an ordinary app, no agent-build record
    store_copy = box.root / "apps" / "wizardapps" / "galaxy-calc"
    store_copy.mkdir(parents=True)
    (store_copy / ".wizard-source").write_text(json.dumps({"source": "standard", "repo": "org/galaxy-calc"}))
    box.installed.add("galaxy-calc")
    assert ab.previews(box.c) == {}
    assert ab.describe(box.c, "galaxy-calc").get("preview") is None


def test_a_normal_install_of_the_same_build_after_a_removed_preview_is_not_a_preview(previews):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    _remove_by_hand(box)
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _sel(box)))   # Install from the owner's link
    assert "galaxy-calc" in box.installed and ab.previews(box.c) == {}
    assert "galaxy-calc" not in json.loads((box.c.home / ab.PREVIEWS).read_text())


def test_another_build_of_the_same_id_is_not_the_old_preview(previews):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    rec = box.root / "apps" / "wizardapps" / "galaxy-calc" / ".wizard-source"
    rec.write_text(json.dumps({**json.loads(rec.read_text()), "sha256": "f" * 64}))   # not the recorded build
    assert ab.previews(box.c) == {}


def test_uninstall_prunes_the_preview_marker(previews, monkeypatch):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    rt = SimpleNamespace(uninstall=lambda urn: _remove_by_hand(box), wait_status=lambda urn, want, timeout=0: "missing")
    box.c.runtipi = lambda: rt
    monkeypatch.setattr(cli, "network_step", lambda c_, rt_: {})
    monkeypatch.setattr(cli, "_net_brief", lambda net: {})
    monkeypatch.setattr(cli, "write_registry", lambda c_, rt_=None: {"apps": []})
    assert cli.uninstall(box.c, "galaxy-calc", force=True)["removed"] is True
    assert json.loads((box.c.home / ab.PREVIEWS).read_text()) == {}
    # a later install of the same id from the Store is an ordinary app
    box.installed.add("galaxy-calc")
    assert ab.previews(box.c) == {}


def test_the_same_build_again_is_current_only_for_its_own_chats_preview(previews, monkeypatch):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    assert ab.current(box.c, ss.resolve(box.c, "galaxy-calc", _psel(box))) is True
    other = ss.resolve(box.c, "galaxy-calc", _psel(box, session="wizard_2_chat"))
    assert ab.current(box.c, other) is False                 # another chat: execute() moves it, never a bare 200
    ss.execute(box.c, "galaxy-calc", other)
    assert ab.previews(box.c)["galaxy-calc"]["session"] == "wizard_2_chat"
    assert [k for k, _, _ in box.calls] == ["install"]        # the same build: nothing reinstalled
    ab.save_preview(box.c, "galaxy-calc")
    again = ss.resolve(box.c, "galaxy-calc", _psel(box, session="wizard_2_chat"))
    assert ab.current(box.c, again) is False                 # saved: the preview is refused, not "already current"
    with pytest.raises(ValueError, match="already in your Apps"):
        ss.execute(box.c, "galaxy-calc", again)
    srv = _serve(box, monkeypatch)
    si._jobs.pop("galaxy-calc", None)
    try:
        code, got = _call(srv, "POST", "/galaxy-calc", _psel(box, session="wizard_2_chat"))
        assert code == 202 and "already" not in str(got.get("note"))
        assert "already in your Apps" in _wait(srv, "galaxy-calc").get("error", "")
    finally:
        srv.shutdown()
        si._jobs.pop("galaxy-calc", None)
    assert ab.previews(box.c) == {}


def test_a_save_during_a_preview_update_is_not_undone(previews, monkeypatch):
    box = previews
    ss.execute(box.c, "galaxy-calc", ss.resolve(box.c, "galaxy-calc", _psel(box)))
    (box.src / "web" / "styles.css").write_text((box.src / "web" / "styles.css").read_text() + "\n/* v2 */\n")
    sel2 = ss.resolve(box.c, "galaxy-calc", _psel(box))
    update = cli.app_update

    def saved_while_updating(c_, app, **kw):
        ab.save_preview(box.c, app)                          # the owner taps Save while the update runs
        return update(c_, app, **kw)
    monkeypatch.setattr(cli, "app_update", saved_while_updating)
    ss.execute(box.c, "galaxy-calc", sel2)
    assert [k for k, _, _ in box.calls] == ["install", "update"]
    assert ab.previews(box.c) == {} and json.loads((box.c.home / ab.PREVIEWS).read_text()) == {}


# --- #1507: the host Hermes of an alongside box ------------------------------------------------------------------

REAL_ALONGSIDE_LOAD = cli.alongside.load


@pytest.fixture
def host(tmp_path, monkeypatch):
    """An alongside box: no agent app, the agent is the host Hermes recorded in the Wizard home's alongside.json; it
    builds in its user's ~/.wizard-os/dev (the Wizard home itself)."""
    user = tmp_path / "owner"
    hermes = user / ".hermes"
    hermes.mkdir(parents=True)
    home = user / ".wizard-os"
    home.mkdir()
    (home / "alongside.json").write_text(json.dumps({"mode": "alongside", "agent": {
        "external": True, "id": "host-hermes", "name": "host Hermes", "hermes_home": str(hermes),
        "origin": "http://127.0.0.1:8642", "uid": os.getuid(), "gid": os.getgid()}}))
    root = tmp_path / "rt"
    (root / "apps" / "wizardapps").mkdir(parents=True)
    monkeypatch.setattr(ab, "_user_home", lambda uid, hh: user)   # never the real account's ~/.wizard-os
    installed, calls = set(), []
    c = SimpleNamespace(home=home, runtipi_root=root, index="https://index.test", runtipi=lambda: None)
    monkeypatch.setattr(ab, "_pullable", lambda compose: [])
    monkeypatch.setattr(cli, "installed_ids", lambda rt: set(installed))

    def install(c_, app, **kw):
        calls.append((app, kw))
        shutil.copytree(root / "repos/wizardapps/apps" / app, root / "apps/wizardapps" / app, dirs_exist_ok=True)
        installed.add(app)
        return {"status": "running"}
    monkeypatch.setattr(cli, "install", install)
    monkeypatch.setattr(cli, "write_registry", lambda c_: None)
    monkeypatch.setattr(si, "served_origins", lambda host: {"https://box.example.ts.net:8444"})
    (home / "links.json").write_text(json.dumps({"host": "box.example.ts.net"}))
    return SimpleNamespace(c=c, root=root, home=home, user=user, calls=calls, installed=installed)


def test_the_host_agents_build_is_found_linked_and_installed(host):
    # the box's marker watch makes the host agent's dev folder and tells its build-link the origin and previews
    assert ab.sync_markers(host.c) == [str(host.home / "dev")]
    src = builder.new_app("galaxy-calc", host.home / "dev", "plus/minus calculator", name="Galaxy Calc")
    link = builder.build_link(src, host.home, env={})
    sha = builder.source_hash(src)
    assert link["link"] == f"https://box.example.ts.net:8444/wizard-os-home/?view=install&build=galaxy-calc&sha256={sha}"
    assert link["say"].endswith(builder.PREVIEW_TAP)
    assert ab.find(host.c, "galaxy-calc") == ("host-hermes", host.home / "dev" / "galaxy-calc")
    got = ab.describe(host.c, "galaxy-calc")
    assert (got["agent"], got["sha256"], got["check"]) == ("host-hermes", sha, "ok")
    sel = ss.resolve(host.c, "galaxy-calc", {"source": "build", "build": "galaxy-calc", "sha256": sha,
                                             "operation": "preview", "session": "wizard_1_chat"})
    ss.execute(host.c, "galaxy-calc", sel)
    assert host.calls[0][1]["_record"]["agent"] == "host-hermes"
    rec = json.loads((host.root / "apps/wizardapps/galaxy-calc/.wizard-source").read_text())
    assert (rec["source"], rec["agent"], rec["sha256"]) == ("agent-build", "host-hermes", sha)
    assert ab.previews(host.c)["galaxy-calc"]["session"] == "wizard_1_chat"


def test_the_host_agents_build_is_refused_when_changed_linked_unconfigured_or_doubled(host, tmp_path):
    dev = host.home / "dev"
    dev.mkdir()
    src = builder.new_app("galaxy-calc", dev, "plus/minus calculator", name="Galaxy Calc")
    sel = {"source": "build", "build": "galaxy-calc", "sha256": builder.source_hash(src), "operation": "install"}
    (src / "web" / "styles.css").write_text("/* changed after the link */\n")
    with pytest.raises(ab.BuildError) as e:
        ab.precheck(host.c, sel)
    assert e.value.code == 409 and str(e.value) == ab.CHANGED
    # a symlinked build folder is refused
    outside = tmp_path / "outside" / "evil-app"
    shutil.copytree(src, outside)
    os.symlink(outside, dev / "evil-app")
    with pytest.raises(ab.BuildError, match="link"):
        ab.find(host.c, "evil-app")
    # a symlinked dev folder is not searched
    shutil.move(str(dev), tmp_path / "real-dev")
    os.symlink(tmp_path / "real-dev", dev)
    with pytest.raises(ab.BuildError) as e:
        ab.find(host.c, "galaxy-calc")
    assert e.value.code == 404
    dev.unlink()
    shutil.move(str(tmp_path / "real-dev"), dev)
    assert ab.find(host.c, "galaxy-calc")[0] == "host-hermes"
    # a dev folder another account owns (the record names a different user) is not searched
    doc = json.loads((host.home / "alongside.json").read_text())
    (host.home / "alongside.json").write_text(json.dumps({**doc, "agent": {**doc["agent"], "uid": os.getuid() + 1}}))
    with pytest.raises(ab.BuildError) as e:
        ab.find(host.c, "galaxy-calc")
    assert e.value.code == 404
    # no alongside record: the host's folder is never searched (nothing configured names it)
    (host.home / "alongside.json").unlink()
    with pytest.raises(ab.BuildError) as e:
        ab.find(host.c, "galaxy-calc")
    assert e.value.code == 404
    (host.home / "alongside.json").write_text(json.dumps(doc))
    # the same id built by a container agent too: which one can't be told
    other = _agent(host.root, "second-agent", wizard_type="agent")
    shutil.copytree(src, other / "galaxy-calc")
    with pytest.raises(ab.BuildError) as e:
        ab.find(host.c, "galaxy-calc")
    assert e.value.code == 409 and "host-hermes" in str(e.value) and "second-agent" in str(e.value)


def test_a_host_wizard_os_folder_that_is_a_link_is_not_searched(host, tmp_path, monkeypatch):
    # the App Manager's own home lives elsewhere; the user's ~/.wizard-os is a link to some other folder
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "dev").mkdir(parents=True)
    builder.new_app("galaxy-calc", elsewhere / "dev", "plus/minus calculator", name="Galaxy Calc")
    linked_user = tmp_path / "linked"
    linked_user.mkdir()
    os.symlink(elsewhere, linked_user / ".wizard-os")
    monkeypatch.setattr(ab, "_user_home", lambda uid, hh: linked_user)
    with pytest.raises(ab.BuildError) as e:
        ab.find(host.c, "galaxy-calc")
    assert e.value.code == 404


def test_the_host_agents_build_through_the_store_route(host, monkeypatch):
    dev = host.home / "dev"
    dev.mkdir()
    src = builder.new_app("galaxy-calc", dev, "plus/minus calculator", name="Galaxy Calc")
    srv = _serve(SimpleNamespace(c=host.c), monkeypatch)
    monkeypatch.setattr(cli.alongside, "load", REAL_ALONGSIDE_LOAD)   # this box IS alongside
    si._jobs.pop("galaxy-calc", None)
    try:
        code, got = _call(srv, "GET", "/_builds/galaxy-calc")
        assert code == 200 and got["agent"] == "host-hermes" and got["sha256"] == builder.source_hash(src)
        code, job = _call(srv, "POST", "/galaxy-calc", {"source": "build", "build": "galaxy-calc",
                                                         "sha256": got["sha256"], "operation": "install"})
        assert code == 202 and _wait(srv, "galaxy-calc")["state"] == "installed"
    finally:
        srv.shutdown()
        si._jobs.pop("galaxy-calc", None)
