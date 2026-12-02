"""chatgpt-connection#22: installing an app from Wizard Apps that the box already runs from another store moves that copy
(its data, settings and port) instead of starting a second, empty one; and the install points only the app it
installs at the host dashboard, so the owner's other apps keep their app.env byte for byte."""
import json
import subprocess
from pathlib import Path

import pytest

from wam import app_rename as ar, cli, host_dashboard as hd, store_move as sm


class FakeRT:
    def __init__(self, rows):
        self.rows = rows          # urn -> {"status", "port", "config"}
        self.calls = []

    def installed(self):
        return [{"info": {"urn": urn}, "app": {"appName": urn.split(":")[0], "appStoreSlug": urn.split(":")[1],
                                              "status": r["status"], "port": r["port"]}} for urn, r in self.rows.items()]

    def app(self, urn):
        r = self.rows.get(urn)
        return {"app": {**r, "config": dict(r.get("config") or {})}} if r else {}

    def stop(self, urn):
        self.calls.append(("stop", urn))
        self.rows[urn]["status"] = "stopped"

    def start(self, urn):
        self.calls.append(("start", urn))
        self.rows[urn]["status"] = "running"

    def wait_status(self, urn, want, timeout=0):
        return self.rows[urn]["status"]

    def req(self, method, path, body=None, timeout=0):
        self.calls.append((method, path, body))
        urn = path.split("/")[2]
        self.rows[urn]["port"] = body["port"]
        return {}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Runtipi's app-data and user-config on local disk; the root-side helpers run the same shell steps locally."""
    data, user = tmp_path / "app-data", tmp_path / "user-config"
    monkeypatch.setattr(ar, "_paths", lambda store, app_id: {"data": f"{data}/{store}/{app_id}",
                                                             "user": f"{user}/{store}/{app_id}"})
    monkeypatch.setattr(ar, "_sh", lambda script, *args, stdin=None, timeout=600: subprocess.run(
        ["sh", "-c", script, "_", *args], input=stdin, capture_output=True, timeout=timeout))
    old = data / "core" / "wizard-chatgpt" / "data"
    old.mkdir(parents=True)
    (old / "connection.json").write_text(json.dumps({"status": "connected", "refresh_token": "R0"}))
    (old / "gateway-token.json").write_text(json.dumps({"token": "local"}))
    (user / "core" / "wizard-chatgpt").mkdir(parents=True)
    (user / "core" / "wizard-chatgpt" / "app.env").write_text("WIZARD_CHATGPT_PASSWORD=owner-page-password\n")
    return tmp_path


def free_port(start, avoid=()):
    return start


def test_another_stores_copy_is_stopped_its_port_parked_and_its_data_carried(box):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801,
                                         "config": {"WIZARD_CHATGPT_PASSWORD": "owner-page-password", "port": 18801}},
                 "files:wizardapps": {"status": "running", "port": 8794}})
    moved = sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    assert moved["from"] == "wizard-chatgpt:core" and moved["data"] and moved["env"]
    assert rt.rows["wizard-chatgpt:core"]["status"] == "stopped"     # never two copies renewing one sign-in
    assert rt.rows["wizard-chatgpt:core"]["port"] == 19801           # parked, so the new copy takes 18801
    new = box / "app-data" / "wizardapps" / "wizard-chatgpt" / "data"
    assert json.loads((new / "connection.json").read_text())["refresh_token"] == "R0"
    assert (box / "app-data" / "core" / "wizard-chatgpt" / "data" / "connection.json").exists()   # old data untouched
    assert (box / "user-config" / "wizardapps" / "wizard-chatgpt" / "app.env").read_text() == \
        "WIZARD_CHATGPT_PASSWORD=owner-page-password\n"
    form = sm.form_with(moved, {"HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "x" * 24, "WIZARD_CHATGPT_PASSWORD": ""})
    assert form["port"] == 18801 and form["WIZARD_CHATGPT_PASSWORD"] == "owner-page-password"
    assert form["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"] == "x" * 24
    assert ("stop", "files:wizardapps") not in rt.calls
    assert sm.form_with(moved, {"port": 8796})["port"] == 8796    # an alongside fixed port is kept


def test_generated_values_are_carried_and_removed_again_on_undo(box):
    gen = box / "app-data" / "core" / "wizard-chatgpt" / "app.env"
    gen.write_text("VAPID_PRIVATE=generated-once\n")
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801}})
    moved = sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    new_gen = box / "app-data" / "wizardapps" / "wizard-chatgpt" / "app.env"
    assert new_gen.read_text() == "VAPID_PRIVATE=generated-once\n"
    sm.undo(rt, moved)
    assert not new_gen.exists() and not (box / "user-config" / "wizardapps" / "wizard-chatgpt" / "app.env").exists()


def test_a_failed_copy_puts_the_old_copy_back(box, monkeypatch):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801}})
    monkeypatch.setattr(ar, "rt_copy_tree", lambda a, b: (_ for _ in ()).throw(RuntimeError("disk full")))
    with pytest.raises(sm.MoveError):
        sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    assert rt.rows["wizard-chatgpt:core"] == {"status": "running", "port": 18801}


def test_settings_merge_into_values_the_install_already_wrote(box):
    pre = box / "user-config" / "wizardapps" / "wizard-chatgpt" / "app.env"
    pre.parent.mkdir(parents=True)
    pre.write_text("WIZARD_TRUSTED_HOSTS=box.example.ts.net\nWIZARD_CHATGPT_PASSWORD=new\n")
    old_env = box / "user-config" / "core" / "wizard-chatgpt" / "app.env"
    old_env.write_text("WIZARD_CHATGPT_PASSWORD=owner-page-password\nWIZARD_CHATGPT_AGENT_URL=http://127.0.0.1:18801/v1\n")
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801}})
    moved = sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    assert pre.read_text() == ("WIZARD_TRUSTED_HOSTS=box.example.ts.net\nWIZARD_CHATGPT_PASSWORD=new\n"
                               "WIZARD_CHATGPT_AGENT_URL=http://127.0.0.1:18801/v1\n")
    sm.undo(rt, moved)
    assert pre.read_text() == "WIZARD_TRUSTED_HOSTS=box.example.ts.net\nWIZARD_CHATGPT_PASSWORD=new\n"


def test_no_parking_port_changes_nothing(box):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 64500}})

    def none_free(start, avoid=()):
        raise SystemExit("no free port")
    with pytest.raises(sm.MoveError):
        sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=none_free)
    assert rt.rows["wizard-chatgpt:core"] == {"status": "running", "port": 64500} and rt.calls == []


def test_two_other_copies_are_not_guessed_between(box):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801},
                 "wizard-chatgpt:old": {"status": "running", "port": 18802}})
    with pytest.raises(sm.MoveError):
        sm.plan(rt, "wizard-chatgpt", "wizardapps")
    assert rt.calls == []


def test_undo_tries_every_step(box, monkeypatch):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801}})
    pre = box / "user-config" / "wizardapps" / "wizard-chatgpt" / "app.env"
    pre.parent.mkdir(parents=True)
    pre.write_text("A=1\n")
    moved = sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    monkeypatch.setattr(ar, "rt_write", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk busy")))
    sm.undo(rt, moved)
    assert rt.rows["wizard-chatgpt:core"] == {"status": "running", "port": 18801}


def test_nothing_moves_without_another_stores_copy(box):
    rt = FakeRT({"wizard-chatgpt:wizardapps": {"status": "running", "port": 8801}})
    assert sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port) is None
    assert sm.form_with(None, {"a": "1"}) == {"a": "1"} and rt.calls == []


def test_existing_wizard_apps_data_is_never_overwritten(box):
    keep = box / "app-data" / "wizardapps" / "wizard-chatgpt" / "data"
    keep.mkdir(parents=True)
    (keep / "connection.json").write_text("{}")
    rt = FakeRT({"wizard-chatgpt:core": {"status": "stopped", "port": 18801}})
    moved = sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    assert not moved["data"] and (keep / "connection.json").read_text() == "{}"
    assert ("stop", "wizard-chatgpt:core") not in rt.calls        # already stopped


def test_undo_puts_the_old_copy_back_and_removes_the_carried_sign_in(box):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801}})
    moved = sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    sm.undo(rt, moved)
    assert rt.rows["wizard-chatgpt:core"] == {"status": "running", "port": 18801}
    assert not (box / "app-data" / "wizardapps" / "wizard-chatgpt" / "data").exists()
    assert (box / "app-data" / "core" / "wizard-chatgpt" / "data" / "connection.json").exists()


def test_a_copy_that_will_not_stop_refuses_the_install(box):
    rt = FakeRT({"wizard-chatgpt:core": {"status": "running", "port": 18801}})
    rt.wait_status = lambda urn, want, timeout=0: "running"
    with pytest.raises(sm.MoveError):
        sm.before_install(rt, "wizard-chatgpt", "wizardapps", free_port=free_port)
    assert not (box / "app-data" / "wizardapps").exists()


CLAUDE_COMPOSE = "services:\n  e:\n    environment:\n      U: ${WIZARD_CLAUDE_HERMES_URL:-http://hermes-agent:9119}\n"


def test_install_points_only_the_installed_app_at_the_host_dashboard(tmp_path, monkeypatch):
    rt = tmp_path / "runtipi"
    for app, compose in (("wizard-chatgpt", "services:\n  e:\n    environment:\n      U: ${WIZARD_CHATGPT_HERMES_URL:-http://hermes-agent:9119}\n"),
                         ("wizard-claude", CLAUDE_COMPOSE), ("wizard-tinfoil", CLAUDE_COMPOSE.replace("CLAUDE", "TINFOIL"))):
        d = rt / "apps" / "wizardapps" / app
        d.mkdir(parents=True)
        (d / "docker-compose.yml").write_text(compose)
        (d / "config.json").write_text('{"form_fields":[{"env_variable":"HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"}]}')
    owner_env = {}
    for app in ("wizard-claude", "wizard-tinfoil"):
        p = rt / "user-config" / "wizardapps" / app / "app.env"
        p.parent.mkdir(parents=True)
        p.write_text(f"{app.upper().replace('-', '_')}_OWN=1\nHERMES_DASHBOARD_BASIC_AUTH_PASSWORD=the-owners-own\n")
        owner_env[app] = p.read_bytes()
    monkeypatch.setattr(hd, "tailnet_ip", lambda: "192.0.2.7")
    monkeypatch.setattr(hd, "_systemctl", lambda *a: type("R", (), {"returncode": 0})())
    monkeypatch.setattr(hd, "stale_running", lambda *a: False)
    out = hd.ensure(tmp_path / "wos", rt, "wizardapps", {"wizard-chatgpt", "wizard-claude", "wizard-tinfoil"},
                    "/usr/bin/hermes", "/h", cli.write_user_env, unit_dir=tmp_path / "units", only={"wizard-chatgpt"})
    assert out["changed_apps"] == ["wizard-chatgpt"]
    for app, before in owner_env.items():
        assert (rt / "user-config" / "wizardapps" / app / "app.env").read_bytes() == before
    # `wam alongside` (no `only`) still repairs every consumer, as before.
    full = hd.ensure(tmp_path / "wos", rt, "wizardapps", {"wizard-chatgpt", "wizard-claude", "wizard-tinfoil"},
                     "/usr/bin/hermes", "/h", cli.write_user_env, unit_dir=tmp_path / "units")
    assert sorted(full["changed_apps"]) == ["wizard-claude", "wizard-tinfoil"]


def test_cli_install_asks_for_the_installed_app_only():
    src = Path(cli.__file__).read_text()
    assert "dash = host_dashboard_cmd(c, rt, only={app_id})" in src
    assert "store_move.plan(rt, app_id, STORE)" in src and "store_move.apply(rt, moved, STORE" in src
    assert src.count("store_move.undo(rt, moved)") == 2 and "if wait or moved else" in src
    assert "*((update_wait_s(c),) if moved else ())" in src   # waits as long as the App Manager may take
    plan_at = src.index("moved = store_move.plan(rt, app_id, STORE)")
    assert plan_at < src.index('raise SystemExit(f"{app_id} needs: "')   # a carried setting is not "missing"
    # Nothing touches the old copy before the last step ahead of the install.
    body = src[src.index("def install(c: Config"):src.index("rt.install(urn, form)")]
    assert body.index("store_move.apply(") > body.index("network_step(c, rt, extra={app_id}")
    assert body.index("store_move.apply(") > body.index("inbox_tokens.before_start(")
