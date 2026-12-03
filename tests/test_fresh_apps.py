"""WAM#1279: a fresh install puts Tinfoil on the box (from the App Store), so Welcome's private AI Yes opens its
sign-in at once instead of installing it first. Once per box; an owner's uninstall holds; old boxes get nothing."""
import json
from types import SimpleNamespace

from wam import cli, fresh_apps, release_pins, slots

DEFAULTS = ["wizard-ux", "wizard-agent-service", "hermes-agent", "wizard-chatgpt", "wizard-claude", "files"]


def test_defaults_json_lists_tinfoil_from_its_first_party_repo():
    assert fresh_apps.wanted() == [{"app": "wizard-tinfoil", "repo": "humanitylabs-org/wizard-tinfoil"}]
    # an App Store app, not a release-managed spot default: its own releases keep reaching boxes
    assert "wizard-tinfoil" not in slots.system_apps(json.loads(slots.DEFAULTS_FILE.read_text())["slots"])


def boot(monkeypatch, tmp_path, installed, fail=()):
    """The real `wam bootstrap` on a fake box: spot defaults to install, an install that records what it got."""
    calls = []
    monkeypatch.setattr(release_pins, "load", lambda: None)
    monkeypatch.setattr(cli, "write_registry", lambda c, rt: {"apps": [{"id": a} for a in sorted(installed)]})
    monkeypatch.setattr(slots, "to_install", lambda reg: [a for a in DEFAULTS if a not in installed])
    monkeypatch.setattr(slots, "table", lambda reg: [])
    monkeypatch.setattr(cli, "installed_ids", lambda rt: set(installed))
    monkeypatch.setattr(cli, "release_updates", lambda *a, **k: [])
    monkeypatch.setattr(cli, "settle_browser_boundary", lambda *a: None)
    monkeypatch.setattr(cli, "settle_existing_browser_boundary", lambda *a: None)
    monkeypatch.setattr(cli, "settle_auto_browser_boundary", lambda *a: None)
    monkeypatch.setattr(cli, "settle_connection_mode", lambda *a: None)
    monkeypatch.setattr(cli, "network_step", lambda *a: {})
    monkeypatch.setattr(cli, "relink_fresh_agent", lambda *a: None)
    monkeypatch.setattr(cli, "hand_overrides_step", lambda *a: [])

    def install(c, ref, *a, **k):
        calls.append(ref)
        if ref in fail:
            raise SystemExit(f"{ref}: the index could not be reached")
        app = ref.split("/")[-1]
        installed.add(app)
        return {"id": app}
    monkeypatch.setattr(cli, "install", install)
    c = SimpleNamespace(runtipi=lambda: None, home=tmp_path)
    return cli.bootstrap(c), calls


def test_a_fresh_install_installs_tinfoil_after_the_default_apps(monkeypatch, tmp_path):
    installed = set()
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [*DEFAULTS, "humanitylabs-org/wizard-tinfoil"]   # after hermes-agent: it reads the agent's login
    assert "wizard-tinfoil" in installed
    assert out["fresh_install_apps"] == {"installed": ["wizard-tinfoil"], "failed": {}}
    assert out["failed"] == {}
    state = json.loads((tmp_path / fresh_apps.STATE).read_text())
    assert state["new_box"] is True and state["done"] == ["wizard-tinfoil"]


def test_an_owner_who_uninstalls_tinfoil_never_gets_it_back(monkeypatch, tmp_path):
    installed = set()
    boot(monkeypatch, tmp_path, installed)
    installed.discard("wizard-tinfoil")
    out, calls = boot(monkeypatch, tmp_path, installed)   # an update reruns the installer
    assert calls == [] and "wizard-tinfoil" not in installed and "fresh_install_apps" not in out


def test_a_box_that_already_runs_wizard_gets_nothing(monkeypatch, tmp_path):
    installed = set(DEFAULTS)
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [] and "wizard-tinfoil" not in installed
    assert json.loads((tmp_path / fresh_apps.STATE).read_text())["new_box"] is False
    installed.discard("wizard-ux")   # later runs keep that answer
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == ["wizard-ux"]


def test_a_failed_tinfoil_install_never_fails_the_install_and_is_tried_again(monkeypatch, tmp_path):
    installed = set()
    out, calls = boot(monkeypatch, tmp_path, installed, fail=("humanitylabs-org/wizard-tinfoil",))
    assert out["failed"] == {}   # install.sh: neither failed nor degraded; Welcome still installs it on a tap
    assert list(out["fresh_install_apps"]["failed"]) == ["wizard-tinfoil"]
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == ["humanitylabs-org/wizard-tinfoil"] and "wizard-tinfoil" in installed


def test_a_failed_first_inventory_still_finds_the_new_box(monkeypatch, tmp_path):
    """Codex P2: Runtipi didn't answer the inventory before the installs; what this run installed doesn't count."""
    installed = set()
    real = cli._installed_or_none
    first = []
    monkeypatch.setattr(cli, "_installed_or_none", lambda rt: None if not first and not first.append(1) else real(rt))
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls[-1] == "humanitylabs-org/wizard-tinfoil" and "wizard-tinfoil" in installed


def test_already_installed_counts_as_done(monkeypatch, tmp_path):
    installed = set()
    home = tmp_path
    res = fresh_apps.run(home, set(), {"wizard-ux"}, set(DEFAULTS), lambda ref: 1 / 0, lambda: {"wizard-tinfoil"},
                         apps=[{"app": "wizard-tinfoil", "repo": "humanitylabs-org/wizard-tinfoil"}])
    assert res == {"installed": [], "failed": {}}
    assert json.loads((home / fresh_apps.STATE).read_text())["done"] == ["wizard-tinfoil"]
    assert not installed


def test_unknown_before_decides_nothing(tmp_path):
    assert fresh_apps.run(tmp_path, None, set(), set(), lambda ref: None, lambda: set()) is None
    assert not (tmp_path / fresh_apps.STATE).exists()
