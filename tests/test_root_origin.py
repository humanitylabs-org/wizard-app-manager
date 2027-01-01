"""WAM#1923: the shell served on Tailscale's 443 is opened at https://<host>, without a port.

Before: wam copied Serve's `<host>:443` into the origin. No browser sends that, so the Store answered "wrong origin" on
the root address and apps with a saved origin list (Wisdom) answered "Unknown host"."""
import json
from types import SimpleNamespace

import pytest

from wam import boundary_apps, cli, links, root_origin, store_install as si

HOST = "box.example.ts.net"
ROOT, ALIAS = f"https://{HOST}", f"https://{HOST}:8444"
SITE = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8444"}, si.PREFIX: {"Proxy": f"http://127.0.0.1:{si.PORT}"}}}


def serve(**funnel):
    return {"TCP": {"443": {"HTTPS": True}, "8444": {"HTTPS": True}},
            "Web": {f"{HOST}:443": SITE, f"{HOST}:8444": SITE}, **({"AllowFunnel": funnel} if funnel else {})}


@pytest.fixture
def box(tmp_path, monkeypatch):
    c = SimpleNamespace(home=tmp_path / "home", secrets=tmp_path / "secrets", runtipi_root=tmp_path / "rt", cfg=serve())
    c.home.mkdir()
    (c.home / "links.json").write_text(json.dumps({"host": HOST}))
    monkeypatch.setattr(cli.alongside, "load", lambda home: {"shell": {"port": 8444}})
    monkeypatch.setattr(links, "serve_status", lambda: c.cfg)
    monkeypatch.setattr(si, "tailscale_cmd", lambda *a: ["tailscale", *a])
    monkeypatch.setattr(si.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=json.dumps(c.cfg)))
    return c


def test_only_the_default_https_port_is_dropped():
    assert root_origin.browser_origin(f"{HOST}:443") == ROOT
    assert root_origin.browser_origin(f"{ROOT}:443/") == ROOT
    assert root_origin.browser_origin(f"{HOST}:8444") == ALIAS
    assert root_origin.browser_origin(f"{HOST}:8443") == f"{ROOT}:8443"
    assert root_origin.browser_origin("http://127.0.0.1:443") == "http://127.0.0.1:443"


def test_the_store_accepts_the_origin_a_browser_sends_from_the_root_address(box, monkeypatch):
    monkeypatch.setattr(si, "own_ips", lambda: {"fd00::1"})
    got = si.served_origins(HOST)
    assert got == {ROOT, ALIAS}
    headers = {"Tailscale-User-Login": "o@example.com", "X-Forwarded-For": "fd00::9", "X-Wizard-Store": "1",
               "Content-Type": "application/json"}
    assert si.check_request({**headers, "Origin": ROOT}, "o@example.com", got) is None
    assert si.check_request({**headers, "Origin": f"{ROOT}:443"}, "o@example.com", got) is None   # the same origin
    for other in (f"http://{HOST}", f"http://{HOST}:443", HOST, f"{ROOT}:443:443", "https://evil.test:443", ""):
        assert si.check_request({**headers, "Origin": other}, "o@example.com", got) == "wrong origin"
    assert si.check_request({**headers, "Origin": f"{ROOT}:9999"}, "o@example.com", got) == "wrong origin"


def test_a_required_origin_list_gets_the_root_address(box):
    field = {"type": "text", "env_variable": "WISDOM_ORIGINS", "required": True, "default": ""}
    assert cli.build_form(box, "wisdom", {"form_fields": [field]}, {})[0]["WISDOM_ORIGINS"] == f"{ROOT},{ALIAS}"


def test_a_root_address_open_to_the_internet_is_still_left_out(box):
    box.cfg = serve(**{f"{HOST}:443": True})
    assert cli.shell_origins(box) == {ALIAS}
    box.cfg = serve(**{f"{HOST}:443": False, f"{HOST}:8444": True})
    assert cli.shell_origins(box) == {ROOT}


def test_builder_apps_trust_the_root_address_once(box):
    recipe = box.runtipi_root / "apps" / cli.STORE / "mr"
    recipe.mkdir(parents=True)
    (recipe / "docker-compose.yml").write_text("environment:\n  WIZARD_TRUSTED_HOSTS: ${WIZARD_TRUSTED_HOSTS:-}\n")
    (box.home / "settings.json").write_text(json.dumps({"network": {"base_url": f"{ROOT}:443"}}))
    assert cli.trusted_origin_env(box, "mr") == {"WIZARD_TRUSTED_HOSTS": f"{HOST}:8444,{HOST}",
                                                 "WIZARD_TRUSTED_ORIGINS": f"{ALIAS},{ROOT}"}


def test_a_window_on_the_root_address_is_the_shells_own_origin():
    for url, origins in ((f"{ROOT}:443/tg-style/", [ROOT]), (f"{ROOT}/tg-style/", [f"{ROOT}:443"])):
        assert boundary_apps.same_origin("tg-style", url, "humanitylabs-org/telegram", origins)
    assert not boundary_apps.same_origin("tg-style", f"{ROOT}:9999/tg-style/", "humanitylabs-org/telegram", [ROOT])


# ---- apps already saved with the wrong address

class Runtipi:
    def __init__(self, **configs):
        self.configs, self.patched = configs, []

    def installed(self):
        return [{"info": {"urn": f"{a}:{cli.STORE}"}} for a in self.configs]

    def app(self, urn):
        return {"app": {"status": "running", "config": self.configs[urn.split(":")[0]]}}

    def req(self, method, path, body=None, timeout=None):
        app_id = path.split("/")[2].split(":")[0]
        assert (method, path) == ("PATCH", f"/app-lifecycle/{app_id}:{cli.STORE}/update-config")
        self.configs[app_id] = body
        self.patched.append(app_id)


@pytest.fixture
def heal(box, monkeypatch):
    box.live, box.restarted, box.restart = {}, [], "recreated"

    def recreate(c, rt, ids):
        box.restarted += ids
        return {i: box.restart for i in ids}
    monkeypatch.setattr(cli, "recreate_apps", recreate)
    monkeypatch.setattr(boundary_apps, "_container_env", lambda app_id, store: box.live.get(app_id, {}))

    def app(app_id, *fields):
        d = box.runtipi_root / "apps" / cli.STORE / app_id
        d.mkdir(parents=True)
        (d / "config.json").write_text(json.dumps({"form_fields": [
            {"type": "text", "env_variable": f, "required": True, "default": ""} for f in fields]}))
    box.add = app
    return box


def test_a_saved_list_is_corrected_and_only_that_app_restarts(heal):
    heal.add("wisdom", "WISDOM_ORIGINS")
    heal.add("other", "OTHER_ORIGINS")
    heal.add("plain")
    rt = Runtipi(wisdom={"port": 9230, "WISDOM_ORIGINS": f"{ROOT}:443,{ALIAS}"},
                 other={"OTHER_ORIGINS": f"{ROOT},{ALIAS}"}, plain={})
    assert root_origin.heal(heal, rt) == ["wisdom"] == heal.restarted
    assert rt.configs["wisdom"] == {"port": 9230, "WISDOM_ORIGINS": f"{ROOT},{ALIAS}"}
    heal.live["wisdom"] = {"WISDOM_ORIGINS": f"{ROOT},{ALIAS}"}
    assert root_origin.heal(heal, rt) == [] and rt.patched == ["wisdom"]   # once


def test_a_restart_that_failed_is_tried_again(heal, capsys):
    heal.add("wisdom", "WISDOM_ORIGINS")
    rt = Runtipi(wisdom={"WISDOM_ORIGINS": f"{ROOT}:443"})
    heal.restart, heal.live["wisdom"] = "error: busy", {"WISDOM_ORIGINS": f"{ROOT}:443"}
    root_origin.heal(heal, rt)
    assert "did not restart" in capsys.readouterr().err
    assert root_origin.heal(heal, rt) == ["wisdom"] and rt.patched == ["wisdom"]


@pytest.mark.parametrize("folder", ["user-config", "app-data"])
def test_a_builder_apps_trusted_list_is_corrected(heal, folder):
    heal.add("mr")
    env = heal.runtipi_root / folder / cli.STORE / "mr" / "app.env"
    env.parent.mkdir(parents=True)
    env.write_text(f"KEEP=1\nWIZARD_TRUSTED_ORIGINS={ALIAS},{ROOT}:443\n")
    rt = Runtipi(mr={})
    assert root_origin.heal(heal, rt) == ["mr"] and not rt.patched
    user = heal.runtipi_root / "user-config" / cli.STORE / "mr" / "app.env"
    assert f"WIZARD_TRUSTED_ORIGINS={ALIAS},{ROOT}" in user.read_text().splitlines()
    assert root_origin.heal(heal, rt) == []


def test_one_app_that_cannot_be_corrected_never_stops_the_rest(heal, capsys):
    for a in ("bad", "wisdom"):
        heal.add(a, "X_ORIGINS")
    rt = Runtipi(bad={"X_ORIGINS": f"{ROOT}:443"}, wisdom={"X_ORIGINS": f"{ROOT}:443"})
    real = rt.req

    def req(method, path, body=None, timeout=None):
        if "/bad:" in path:
            raise RuntimeError("Runtipi is busy")
        real(method, path, body, timeout)
    rt.req = req
    assert root_origin.heal(heal, rt) == ["wisdom"]
    assert "bad's Wizard address was not corrected" in capsys.readouterr().err


# ---- wizard-os#2030: apps saved before Wizard was served at the root address

@pytest.fixture
def old(heal):
    """A builder-made app installed while the shell was only on :8444."""
    def add(app_id="importer", folder="user-config", origins=ALIAS, hosts=f"{HOST}:8444"):
        heal.add(app_id)
        (heal.runtipi_root / "apps" / cli.STORE / app_id / "docker-compose.yml").write_text(
            "environment:\n  WIZARD_TRUSTED_HOSTS: ${WIZARD_TRUSTED_HOSTS:-}\n")
        env = heal.runtipi_root / folder / cli.STORE / app_id / "app.env"
        env.parent.mkdir(parents=True)
        env.write_text(f"KEEP=1\nWIZARD_TRUSTED_HOSTS={hosts}\nWIZARD_TRUSTED_ORIGINS={origins}\n")
        return heal.runtipi_root / "user-config" / cli.STORE / app_id / "app.env"
    return add


@pytest.mark.parametrize("folder", ["user-config", "app-data"])
def test_a_list_without_the_root_address_gets_it_and_only_that_app_restarts(heal, old, folder):
    from wam.runtipi import read_env
    user = old(folder=folder)
    fine = old("fine", origins=f"{ALIAS},{ROOT}", hosts=f"{HOST}:8444,{HOST}")
    before, rt = fine.read_bytes(), Runtipi(importer={}, fine={})
    assert root_origin.heal(heal, rt) == ["importer"] == heal.restarted
    env = read_env(user)
    assert env["WIZARD_TRUSTED_ORIGINS"].split(",") == [ALIAS, ROOT]
    assert env["WIZARD_TRUSTED_HOSTS"].split(",") == [f"{HOST}:8444", HOST]
    assert fine.read_bytes() == before and not rt.patched
    heal.live["importer"] = env
    assert root_origin.heal(heal, rt) == []   # once


@pytest.mark.parametrize("config", [
    serve(**{f"{HOST}:443": True}),                                                          # open to the internet
    {"TCP": {"8444": {"HTTPS": True}}, "Web": {f"{HOST}:8444": SITE}},                       # not served there
    {**serve(), "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}},   # something else
])
def test_a_root_address_that_is_not_a_private_wizard_is_never_added(heal, old, config):
    user = old()
    heal.add("wisdom", "WISDOM_ORIGINS")
    rt, before, heal.cfg = Runtipi(importer={}, wisdom={"WISDOM_ORIGINS": ALIAS}), user.read_bytes(), config
    assert root_origin.heal(heal, rt) == [] and user.read_bytes() == before and not rt.patched


def test_an_unreadable_serve_changes_nothing(heal, old, monkeypatch, capsys):
    def busy():
        raise links.ServeUnavailable("busy")
    monkeypatch.setattr(links, "serve_status", busy)
    user = old()
    before = user.read_bytes()
    assert root_origin.heal(heal, Runtipi(importer={})) == [] and user.read_bytes() == before
    assert "was not read (busy)" in capsys.readouterr().err


def test_an_apps_own_setting_gets_the_root_address_only_beside_another_wizard_address(heal):
    for a in ("wisdom", "own", "empty"):
        heal.add(a, "X_ORIGINS")
    heal.add("podcasts", "WIZARD_TRUSTED_ORIGINS")   # some apps offer the builder list as a setting
    rt = Runtipi(wisdom={"X_ORIGINS": ALIAS}, own={"X_ORIGINS": "https://notes.example.com"}, empty={"X_ORIGINS": ""},
                 podcasts={"WIZARD_TRUSTED_ORIGINS": "https://pods.example.com"})
    assert root_origin.heal(heal, rt) == ["wisdom"] == rt.patched
    assert rt.configs["wisdom"] == {"X_ORIGINS": f"{ALIAS},{ROOT}"}


def test_an_app_installed_before_the_tailscale_sign_in_gets_host_and_root_address(heal, old):
    from wam.runtipi import read_env
    user = old(origins="http://127.0.0.1:8799", hosts="127.0.0.1:8799")
    assert root_origin.heal(heal, Runtipi(importer={})) == ["importer"]
    env = read_env(user)
    assert {ROOT, ALIAS} < set(env["WIZARD_TRUSTED_ORIGINS"].split(","))
    assert HOST in env["WIZARD_TRUSTED_HOSTS"].split(",")


@pytest.mark.parametrize("value", [ALIAS, f"{ALIAS},{ROOT}:443"])
def test_a_setting_the_box_file_overrides_is_corrected_there_too(heal, value):
    heal.add("wisdom", "X_ORIGINS")
    env = heal.runtipi_root / "user-config" / cli.STORE / "wisdom" / "app.env"
    env.parent.mkdir(parents=True)
    env.write_text(f"X_ORIGINS={value}\n")
    rt = Runtipi(wisdom={"X_ORIGINS": value})
    assert root_origin.heal(heal, rt) == ["wisdom"]
    assert env.read_text() == f"X_ORIGINS={ALIAS},{ROOT}\n"
    heal.live["wisdom"] = {"X_ORIGINS": f"{ALIAS},{ROOT}"}
    assert root_origin.heal(heal, rt) == []


def test_a_failed_restart_is_retried_but_a_list_fixed_in_the_override_is_not(heal, old):
    user = old()
    rt, heal.restart = Runtipi(importer={}), "error: busy"
    heal.live["importer"] = {"WIZARD_TRUSTED_ORIGINS": ALIAS}
    assert root_origin.heal(heal, rt) == ["importer"]
    assert root_origin.heal(heal, rt) == ["importer"]
    override = user.with_name("docker-compose.yml")
    override.write_text("environment:\n  WIZARD_TRUSTED_ORIGINS: ${WIZARD_TRUSTED_ORIGINS:-}\n")   # follows the saved one
    assert root_origin.heal(heal, rt) == ["importer"]
    override.write_text(f"environment:\n  WIZARD_TRUSTED_ORIGINS: {ALIAS}\n")
    assert root_origin.heal(heal, rt) == []
