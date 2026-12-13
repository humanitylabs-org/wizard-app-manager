"""Fresh boxes: a Store-installed builder app must answer its own private address.

Before: trusted_origin_env() returned {} without alongside.json, so on a fresh box an app like Morning Report got
empty WIZARD_TRUSTED_HOSTS and answered its published https://<box>:<port>/ with 403 "Unknown host".
"""
import json

from wam import cli

HOST = "box.tail1.ts.net"
REG = {"apps": [{"id": "wizard-ux", "provides": ["shell"], "health": "http://127.0.0.1:8796/shell-health"},
                {"id": "wizard-agent-service", "provides": ["agent-service"], "health": "http://127.0.0.1:8797/wizard/health"}]}

LOOP = {"WIZARD_TRUSTED_HOSTS": "127.0.0.1:8802,localhost:8802",
        "WIZARD_TRUSTED_ORIGINS": "http://127.0.0.1:8802,http://localhost:8802"}


def _box(tmp_path, monkeypatch, alongside_state=None, compose="environment:\n  WIZARD_TRUSTED_HOSTS: ${WIZARD_TRUSTED_HOSTS:-}\n"):
    c = cli.Config()
    c.runtipi_root, c.home = tmp_path / "rt", tmp_path / "home"
    comp = c.runtipi_root / "repos" / cli.STORE / "apps/mr/docker-compose.yml"
    comp.parent.mkdir(parents=True)
    comp.write_text(compose)
    c.home.mkdir()
    (c.home / "links.json").write_text(json.dumps({"host": HOST}))
    (c.home / "apps.json").write_text(json.dumps(REG))
    monkeypatch.setattr(cli.alongside, "load", lambda h: alongside_state)
    return c


def test_fresh_box_trusts_the_shell_origin_and_the_apps_own_private_address(tmp_path, monkeypatch):
    c = _box(tmp_path, monkeypatch)
    assert cli.trusted_origin_env(c, "mr", 8802) == {
        "WIZARD_TRUSTED_HOSTS": f"{HOST}:8796,{HOST}:8802,{HOST},127.0.0.1:8802,localhost:8802",
        "WIZARD_TRUSTED_ORIGINS": f"https://{HOST}:8796,https://{HOST}:8802," + LOOP["WIZARD_TRUSTED_ORIGINS"]}


def test_fresh_box_without_app_port_still_trusts_the_shell(tmp_path, monkeypatch):
    c = _box(tmp_path, monkeypatch)
    assert cli.trusted_origin_env(c, "mr") == {"WIZARD_TRUSTED_HOSTS": f"{HOST}:8796,{HOST}",
                                              "WIZARD_TRUSTED_ORIGINS": f"https://{HOST}:8796"}


def test_alongside_is_unchanged(tmp_path, monkeypatch):
    c = _box(tmp_path, monkeypatch, {"mode": "alongside", "shell": {"port": 8806}})
    assert cli.trusted_origin_env(c, "mr", 8802) == {
        "WIZARD_TRUSTED_HOSTS": f"{HOST}:8806,{HOST},127.0.0.1:8802,localhost:8802",
        "WIZARD_TRUSTED_ORIGINS": f"https://{HOST}:8806,http://127.0.0.1:8802,http://localhost:8802"}


def test_without_a_tailnet_host_the_app_still_trusts_its_own_address(tmp_path, monkeypatch):
    """#1584 / try-wizard#409: no tailnet name (before sign-in) gave {} and the app refused even 127.0.0.1:<port>."""
    from wam import links
    monkeypatch.setattr(links, "tailnet", lambda: {"state": "missing", "host": ""})
    c = _box(tmp_path, monkeypatch)
    (c.home / "links.json").write_text("{}")
    assert cli.trusted_origin_env(c, "mr", 8802) == LOOP
    assert cli.trusted_origin_env(c, "mr") == {}   # nothing known at all: nothing written
    c = _box(tmp_path / "c", monkeypatch, compose="plain: app\n")
    assert cli.trusted_origin_env(c, "mr", 8802) == {}   # the recipe takes no trusted hosts
    c = _box(tmp_path / "d", monkeypatch)
    (c.home / "links.json").write_text(json.dumps({"host": "evil host/x"}))
    assert cli.trusted_origin_env(c, "mr", 8802) == LOOP


def test_no_shell_port_still_trusts_the_tailnet_name_and_its_serve_ports(tmp_path, monkeypatch):
    """#1584: a box with a tailnet name but no Runtipi shell in apps.json and no alongside.json (a Hermes agent box)
    gave {}: a private install of Thai answered every request 403 "Unknown host."."""
    from wam import links
    serve = {"TCP": {"8444": {"HTTPS": True}},
             "Web": {f"{HOST}:8444": {"Handlers": {
                 "/": {"Proxy": "http://127.0.0.1:9100"},
                 "/wizard-os-home/store-install": {"Proxy": "http://127.0.0.1:7791"}}}}}
    monkeypatch.setattr(links, "serve_status", lambda: serve)
    c = _box(tmp_path, monkeypatch, compose=(
        "services:\n  wizard-thai:\n    environment:\n      WIZARD_TRUSTED_HOSTS: ${WIZARD_TRUSTED_HOSTS:-}\n"
        "    x-runtipi:\n      is_main: true\n      internal_port: 8861\n"))
    (c.home / "apps.json").write_text(json.dumps({"apps": []}))
    (c.home / "settings.json").write_text(json.dumps({"network": {"base_url": "https://private.example.com"}}))
    env = cli.trusted_origin_env(c, "mr", 8802)
    assert env["WIZARD_TRUSTED_HOSTS"].split(",") == [
        HOST, f"{HOST}:8802", f"{HOST}:8444", "private.example.com", "127.0.0.1:8802", "localhost:8802",
        "wizard-thai:8861"]
    assert env["WIZARD_TRUSTED_ORIGINS"].split(",") == [
        f"https://{HOST}", f"https://{HOST}:8444", f"https://{HOST}:8802", "https://private.example.com",
        "http://127.0.0.1:8802", "http://localhost:8802"]
