"""#1921: after alongside -> standard the apps that sign in through the agent's dashboard kept the host dashboard's
address, and `wam alongside`, which their hint named, took the box back to a Hermes that no longer runs."""
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from wam import alongside, cli, host_dashboard as hd

IP, OTHER = (".".join(("100", "64", "0", n)) for n in "78")      # made-up tailnet addresses
STORE, HOST = cli.STORE, f"http://{IP}:9119"
REAL_RUNS, REAL_ANSWERS = cli.agent_app_runs, hd.answers
OURS, AGENTS = "host-login-0123456789abcdef", "agent-login-0123456789abcdef"
RECIPE = """services:
  {app}-engine:
    environment:
      {var}_HERMES_URL: ${{{var}_HERMES_URL:-http://hermes-agent:9119}}
      {var}_HERMES_PASSWORD: ${{HERMES_DASHBOARD_BASIC_AUTH_PASSWORD:-}}
"""
VARS = {"wizard-claude": "WIZARD_CLAUDE", "importer": "WIZARD_IMPORTER"}


def write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A box that was alongside and is standard now, as the old App Manager left it."""
    home, root = tmp_path / "wos", tmp_path / "runtipi"
    write(hd.env_path(home), f"{hd.USERNAME_VAR}=hermes\n{hd.PASSWORD_VAR}={OURS}\n")
    apps = {"hermes-agent": "running"}
    b = SimpleNamespace(root=root, home=home, apps=apps, log=[], containers={}, fail=set())
    write(root / "apps" / STORE / "hermes-agent" / "docker-compose.yml", hd.PASSWORD_VAR)
    write(root / "apps" / STORE / "hermes-agent" / "config.json", "{}")
    write(root / "app-data" / STORE / "hermes-agent" / "app.env", f"{hd.PASSWORD_VAR}={AGENTS}\n")
    for app, var in VARS.items():
        apps[app] = "running"
        write(root / "apps" / STORE / app / "docker-compose.yml", RECIPE.format(app=app, var=var))
        write(root / "apps" / STORE / app / "config.json", "{}")
        write(root / "app-data" / STORE / app / "app.env", f"{hd.PASSWORD_VAR}=made-up-at-install\n")
        write(b.root / "user-config" / STORE / app / "app.env",
              f"KEEP=1\n{hd.PASSWORD_VAR}={OURS}\n{hd.USERNAME_VAR}=hermes\n{var}_HERMES_URL={HOST}\n")
        b.containers[app] = {f"{var}_HERMES_URL": HOST, f"{var}_HERMES_PASSWORD": OURS}

    class RT:
        def app(self, urn):
            a = urn.split(":")[0]
            return {"app": {"status": apps[a], "config": {"mine": a}}} if a in apps else {}

        def req(self, method, path, body=None, timeout=None):
            app = path.split("/")[2].split(":")[0]
            b.log.append(("save", app, body))
            write(root / "app-data" / STORE / app / "app.env", "".join(f"{k}={v}\n" for k, v in body.items()))
    b.rt = RT()
    b.c = SimpleNamespace(home=home, runtipi_root=root, runtipi=lambda: b.rt)

    def lifecycle(c, verb, urn, timeout=300):
        app = urn.split(":")[0]
        b.log.append((verb, app))
        if app in b.fail:
            return {"error": "restart did not finish"}
        apps[app] = "running"
        if app in VARS:
            env = b.env(app)
            b.containers[app] = {f"{VARS[app]}_HERMES_URL": env.get(f"{VARS[app]}_HERMES_URL", hd.STANDARD_URL),
                                 f"{VARS[app]}_HERMES_PASSWORD": env[hd.PASSWORD_VAR]}
        return {"status": "running"}
    b.env = lambda app: hd.settings(root, STORE, app)
    b.did = lambda verb: [x[1] for x in b.log if x[0] == verb]
    monkeypatch.setattr(cli, "app_lifecycle", lifecycle)
    monkeypatch.setattr(cli, "installed_ids", lambda rt: set(apps))
    monkeypatch.setattr(hd, "tailnet_ip", lambda: IP)
    monkeypatch.setattr(hd, "running_env", lambda app, store: [b.containers[app]] if app in b.containers else [])
    return b


def connected(b, app):
    return b.containers[app] == {f"{VARS[app]}_HERMES_URL": hd.STANDARD_URL, f"{VARS[app]}_HERMES_PASSWORD": AGENTS}


def test_apps_move_to_the_agent_apps_dashboard_with_its_login_once(box):
    out = cli.standard_dashboard(box.c, box.rt)
    assert out == {"restarted": ["importer", "wizard-claude"], "errors": {}}
    assert all(connected(box, a) for a in VARS)
    assert (box.root / "user-config" / STORE / "importer" / "app.env").read_text() == "KEEP=1\n"
    assert box.log[0][2] == {"mine": "importer", hd.PASSWORD_VAR: AGENTS, hd.USERNAME_VAR: "hermes"}
    box.log.clear()
    assert cli.standard_dashboard(box.c, box.rt) is None and box.log == []


def test_an_address_the_owner_set_stays(box):
    f = box.root / "user-config" / STORE / "importer" / "app.env"
    f.write_text(f"WIZARD_IMPORTER_HERMES_URL=http://{OTHER}:9119\n{hd.PASSWORD_VAR}=their-login\n")
    before = f.read_text()
    assert cli.standard_dashboard(box.c, box.rt)["restarted"] == ["wizard-claude"]
    assert f.read_text() == before and "importer" not in box.did("save")


def test_a_login_the_owner_set_stays_and_never_restarts_the_app(box):
    f = box.root / "user-config" / STORE / "importer" / "app.env"
    f.write_text(f"{hd.PASSWORD_VAR}=their-login\n")
    assert cli.standard_dashboard(box.c, box.rt)["restarted"] == ["wizard-claude"]
    assert cli.standard_dashboard(box.c, box.rt) is None and f.read_text() == f"{hd.PASSWORD_VAR}=their-login\n"


def test_a_default_address_with_a_slash_is_the_same_address(box):
    cli.standard_dashboard(box.c, box.rt)
    box.containers["importer"]["WIZARD_IMPORTER_HERMES_URL"] += "/"
    assert cli.standard_dashboard(box.c, box.rt) is None


def test_our_lines_go_after_the_box_got_another_tailnet_address(box, monkeypatch):
    monkeypatch.setattr(hd, "tailnet_ip", lambda: None)
    cli.standard_dashboard(box.c, box.rt)
    assert all(connected(box, a) for a in VARS)


def test_a_failed_restart_is_tried_again_by_the_next_run(box):
    box.fail.add("importer")
    assert "importer" in cli.standard_dashboard(box.c, box.rt)["errors"]
    box.fail.clear()
    assert cli.standard_dashboard(box.c, box.rt)["restarted"] == ["importer"] and connected(box, "importer")


def test_a_stopped_app_is_set_right_and_stays_stopped(box):
    box.apps["importer"] = "stopped"
    cli.standard_dashboard(box.c, box.rt)
    assert box.did("restart") == ["wizard-claude"] and box.env("importer")[hd.PASSWORD_VAR] == AGENTS


def test_apps_wait_for_the_agent_app_but_the_old_address_goes_at_once(box):
    del box.apps["hermes-agent"]
    assert cli.standard_dashboard(box.c, box.rt) is None and box.log == []
    assert "WIZARD_IMPORTER_HERMES_URL" not in box.env("importer")


def test_a_box_that_never_ran_alongside_or_still_does_is_not_touched(box):
    f = box.root / "user-config" / STORE / "importer" / "app.env"
    before = f.read_text()
    alongside.save(box.home, {"mode": "alongside", "agent": {"origin": "http://127.0.0.1:1"}})
    assert cli.standard_dashboard(box.c, box.rt) is None
    alongside.disable(box.home)
    hd.env_path(box.home).unlink()
    assert cli.standard_dashboard(box.c, box.rt) is None
    assert f.read_text() == before and box.log == []


def test_an_update_of_one_app_sets_only_that_one_right_and_leaves_the_restart_to_it(box):
    cli.connect_dashboard(box.c, box.rt, "importer")
    assert box.did("save") == ["importer"] and box.did("restart") == []
    assert "WIZARD_IMPORTER_HERMES_URL" not in box.env("importer")
    assert box.env("wizard-claude")["WIZARD_CLAUDE_HERMES_URL"] == HOST     # the next update's, with its restart


def test_an_update_on_an_alongside_box_points_that_app_at_the_host(box, monkeypatch):
    alongside.save(box.home, {"mode": "alongside", "agent": {"origin": HOST, "hermes_home": "/h"}})
    monkeypatch.setattr(alongside, "api_up", lambda origin, timeout=3: True)
    monkeypatch.setattr(alongside, "hermes_binary", lambda: "/usr/bin/hermes")
    for app, var in VARS.items():
        write(box.root / "user-config" / STORE / app / "app.env", f"{var}_HERMES_URL=old\n")
    cli.connect_dashboard(box.c, box.rt, "importer")
    assert box.env("importer")["WIZARD_IMPORTER_HERMES_URL"] == HOST and box.env("importer")[hd.PASSWORD_VAR] == OURS
    assert box.env("wizard-claude")["WIZARD_CLAUDE_HERMES_URL"] == "old" and box.did("restart") == []


def test_off_connects_the_apps_and_starts_an_agent_app_that_was_stopped(box, monkeypatch):
    box.apps["hermes-agent"] = "stopped"
    alongside.save(box.home, {"mode": "alongside", "shell": {}, "agent": {
        "hermes_home": str(box.home / ".hermes"), "origin": "http://127.0.0.1:1", "uid": 1, "gid": 1}})
    monkeypatch.setattr(cli, "finish_alongside_off", lambda c: {})
    out = cli.alongside_cmd(box.c, False, True, None, None)
    assert box.did("start") == ["hermes-agent"] and all(connected(box, a) for a in VARS)
    assert out["agent_dashboard"] == {"restarted": ["importer", "wizard-claude"], "errors": {},
                                      "cleared": ["importer", "wizard-claude"]}


# ---- `wam alongside` on a box with its own agent

def test_alongside_changes_nothing_while_the_agent_app_runs(box, monkeypatch):
    monkeypatch.delenv("WIZARD_MODE", raising=False)
    monkeypatch.setattr(cli, "agent_app_runs", REAL_RUNS)
    states = ["running"]
    monkeypatch.setattr(cli, "_app_container_states", lambda urn: states)
    monkeypatch.setattr(alongside, "enable", lambda *a, **k: pytest.fail("the box went alongside"))
    with pytest.raises(SystemExit, match="nothing was changed.*wam app stop hermes-agent"):
        cli.alongside_cmd(box.c, False, False, None, None)
    assert alongside.load(box.home) is None
    states[:] = ["exited"]
    assert cli.alongside_refusal(box.c, box.home, False) is None


@pytest.mark.parametrize("chosen,up,refused", [(True, True, False), (True, False, True), (False, True, True)])
def test_a_choice_for_the_host_hermes_counts_only_while_it_answers(box, monkeypatch, chosen, up, refused):
    monkeypatch.setattr(cli, "agent_app_runs", lambda c: True)
    monkeypatch.setattr(alongside, "api_up", lambda origin, timeout=3: up)
    assert bool(cli.alongside_refusal(box.c, box.home, chosen)) is refused
    alongside.save(box.home, {"mode": "alongside"})      # an update of an alongside box
    assert cli.alongside_refusal(box.c, box.home, chosen) is None


def test_apps_are_never_pointed_at_a_dead_host_hermes_beside_the_agent_app(box, monkeypatch):
    alongside.save(box.home, {"mode": "alongside", "agent": {"origin": "http://127.0.0.1:1", "hermes_home": "/h"}})
    monkeypatch.setattr(alongside, "api_up", lambda origin, timeout=3: False)
    monkeypatch.setattr(cli, "agent_app_runs", lambda c: True)
    monkeypatch.setattr(hd, "ensure", lambda *a, **k: pytest.fail("pointed at the host"))
    assert cli.host_dashboard_cmd(box.c, box.rt)["state"] == "refused"


# ---- ready only when it answers

@pytest.mark.parametrize("code,ok", [(200, True), (401, True), (502, False)])
def test_any_page_of_the_dashboard_is_an_answer(code, ok):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(code)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    try:
        assert REAL_ANSWERS(url, 0) is ok
    finally:
        srv.shutdown()
        srv.server_close()
    assert REAL_ANSWERS(url, 0) is False


def test_something_else_on_the_port_is_not_an_answer():
    srv = socket.create_server(("127.0.0.1", 0))

    def talk():
        with srv.accept()[0] as s:
            s.recv(1000)
            s.sendall(b"not http\r\n\r\n")
    threading.Thread(target=talk, daemon=True).start()
    with srv:
        assert REAL_ANSWERS(f"http://127.0.0.1:{srv.getsockname()[1]}", 0) is False


@pytest.mark.parametrize("apply", [True, False])
def test_a_dashboard_that_does_not_answer_is_not_ready(box, monkeypatch, apply):
    monkeypatch.setattr(hd, "answers", lambda url, wait=0: False)
    out = hd.ensure(box.home, box.root, STORE, set(box.apps), "/usr/bin/hermes", "/h", cli.write_user_env, apply=apply)
    assert out["state"] == "error" and f"does not answer at {HOST}" in out["error"]
