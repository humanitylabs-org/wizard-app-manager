"""#1672: a first install must make the app's Runtipi user-config folder even when Runtipi's user-config/<store>
is root-owned 755 (owner boxes; wam runs as the owner's user)."""
import os
import subprocess

import pytest

from wam import app_rename, cli, gateway_keys, inbox_tokens
from wam.gateway_keys import RuntipiFiles

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root can write the root-owned folder anyway")


@pytest.fixture
def root_owned(tmp_path, monkeypatch):
    """A Runtipi root whose user-config/wizardapps the test user cannot write, and a stand-in for `docker exec
    runtipi sh -c` that runs the real script with root's right to write there (/data is the Runtipi root)."""
    rt = tmp_path / "rt"
    store = rt / "user-config" / cli.STORE
    store.mkdir(parents=True)
    store.chmod(0o555)
    calls = []

    def as_root(script, *args, stdin=None, timeout=600):
        calls.append(args)
        outer = [str(rt / a[len("/data/"):]) if a.startswith("/data/") else a for a in args]
        store.chmod(0o755)
        try:
            return subprocess.run(["sh", "-c", script, "_", *outer], input=stdin, capture_output=True)
        finally:
            store.chmod(0o555)
    monkeypatch.setattr(app_rename, "_sh", as_root)
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", RuntipiFiles)   # conftest turns the container off
    yield rt, calls
    store.chmod(0o755)


def test_folder_is_made_for_wam_owner_only(root_owned):
    rt, calls = root_owned
    d = gateway_keys.user_config_dir(rt, "phone-watcher")
    st = d.stat()
    assert d.is_dir() and (st.st_uid, st.st_gid) == (os.getuid(), os.getgid())
    assert st.st_mode & 0o777 == 0o700
    assert calls and calls[0][0] == f"/data/user-config/{cli.STORE}/phone-watcher"
    assert gateway_keys.user_config_dir(rt, "phone-watcher") == d and len(calls) == 1   # existing: left as it is


def test_trusted_hosts_and_inbox_token_write_into_a_new_app_folder(root_owned):
    rt, _ = root_owned
    p = cli.write_user_env(rt, "phone-watcher", {"WIZARD_TRUSTED_HOSTS": "box.tail1.ts.net"})
    inbox_tokens._write_user_env(rt, "phone-watcher", {"WIZARD_INBOX_TOKEN": "t"})
    assert p.read_text().splitlines() == ["WIZARD_TRUSTED_HOSTS=box.tail1.ts.net", "WIZARD_INBOX_TOKEN=t"]
    assert p.stat().st_mode & 0o777 == 0o600 and p.stat().st_uid == os.getuid()


def test_first_install_succeeds_without_manual_steps(root_owned, tmp_path, monkeypatch):
    rt, _ = root_owned
    comp = rt / "repos" / cli.STORE / "apps/phone-watcher/docker-compose.yml"
    comp.parent.mkdir(parents=True)
    comp.write_text("services:\n  phone-watcher:\n    environment:\n"
                    "      WIZARD_TRUSTED_HOSTS: ${WIZARD_TRUSTED_HOSTS:-}\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / "links.json").write_text('{"host": "box.tail1.ts.net"}')
    done = []

    class RT:
        def installed(self):
            return [{"info": {"urn": u}} for u in done]

        def app(self, urn):
            return {"info": {"port": 8899}}

        def install(self, urn, form):
            done.append(urn)

        def wait_status(self, urn, want):
            return "running"
    c = cli.Config()
    c.home, c.runtipi_root, c.runtipi = home, rt, lambda: RT()
    monkeypatch.setattr(cli, "ensure_store", lambda *a: None)
    monkeypatch.setattr(cli, "write_registry", lambda *a, **k: {"apps": []})
    monkeypatch.setattr(cli, "build_form", lambda *a, **kw: ({}, []))
    monkeypatch.setattr(cli, "network_step", lambda *a, **k: {})
    monkeypatch.setattr(cli.alongside, "load", lambda *a: None)
    out = cli.install(c, "phone-watcher", _record={"id": "phone-watcher", "repo": "o/wizard-phone-watcher",
                                                   "uses": [], "provides": []})
    assert out["status"] == "running" and done == [f"phone-watcher:{cli.STORE}"]
    env = (rt / "user-config" / cli.STORE / "phone-watcher" / "app.env").read_text()
    assert "WIZARD_TRUSTED_HOSTS=box.tail1.ts.net" in env



def test_a_folder_a_rollback_left_as_roots_is_given_back(root_owned):
    """#1987: after a rolled-back update the app could not be installed again ("override not written")."""
    from types import SimpleNamespace
    from wam import app_updates
    rt, calls = root_owned
    d = gateway_keys.user_config_dir(rt, "wisdom")
    (d / "app.env").write_text("KEPT=1\n")
    d.chmod(0o555)   # root's 0755 folder, seen by this user
    calls.clear()
    app_updates.open_restored_folders(SimpleNamespace(runtipi_root=rt), f"wisdom:{cli.STORE}")
    assert len(calls) == 1 and os.access(d, os.W_OK) and (d / "app.env").read_text() == "KEPT=1\n"
    app_updates.open_restored_folders(SimpleNamespace(runtipi_root=rt), f"notes:{cli.STORE}")
    assert len(calls) == 1 and not (rt / "user-config" / cli.STORE / "notes").exists()
