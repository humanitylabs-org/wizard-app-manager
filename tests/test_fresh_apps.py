"""WAM#1279: a fresh install puts Tinfoil on the box (from the App Store), so Welcome's private AI Yes opens its
sign-in at once instead of installing it first. Once per box; an owner's uninstall holds; old boxes get nothing."""
import json
from types import SimpleNamespace

import pytest

from wam import cli, fresh_apps, release_pins, slots

DEFAULTS = ["wizard-ux", "wizard-agent-service", "hermes-agent", "wizard-chatgpt", "wizard-claude", "files"]


@pytest.fixture(autouse=True)
def _switch_off(monkeypatch):
    """Every box here has the Messenger switch off (no look.json read) unless a test turns it on."""
    monkeypatch.delenv("WIZARD_MESSENGER_DEFAULT", raising=False)
    from wam import feature_switches
    monkeypatch.setattr(feature_switches, "is_on", lambda tid, *a, **k: tid in ON)
    ON.clear()


ON: set = set()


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
        app = "messenger" if ref == MESSENGER else ref.split("/")[-1]   # the repo's app id
        installed.add(app)
        return {"id": app}
    monkeypatch.setattr(cli, "install", install)
    c = SimpleNamespace(runtipi=lambda: None, home=tmp_path)
    return cli.bootstrap(c), calls


def test_a_fresh_install_installs_tinfoil_after_the_default_apps(monkeypatch, tmp_path):
    installed = set()
    out, calls = boot(monkeypatch, tmp_path, installed)
    # after hermes-agent: it reads the agent's login; then Messenger, on every new box (try-wizard#308)
    assert calls == [*DEFAULTS, "humanitylabs-org/wizard-tinfoil", MESSENGER]
    assert "wizard-tinfoil" in installed
    assert out["fresh_install_apps"] == {"installed": ["wizard-tinfoil", "messenger"], "failed": {}}
    assert out["failed"] == {}
    state = json.loads((tmp_path / fresh_apps.STATE).read_text())
    assert state["new_box"] is True and state["done"] == ["wizard-tinfoil", "messenger"]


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
    assert calls[-2:] == ["humanitylabs-org/wizard-tinfoil", MESSENGER] and "wizard-tinfoil" in installed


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


# Tester receipt (PR #1303, first try): the installer installs Tinfoil before the owner signs the box in to Tailscale,
# so Tinfoil got WIZARD_TRUSTED_HOSTS= (empty) and its sign-in page in Welcome answered "Untrusted host.".
HOST = "box.example.ts.net"
COMPOSE = ("services:\n  wizard-tinfoil:\n    environment:\n      WIZARD_TRUSTED_HOSTS: ${WIZARD_TRUSTED_HOSTS:-}\n"
           "      WIZARD_OWNER_LOGINS: ${WIZARD_OWNER_LOGINS:-}\n")


def tinfoil_box(tmp_path, monkeypatch, tailnet=""):
    from wam import links, store_install
    c = cli.Config()
    c.runtipi_root, c.home = tmp_path / "rt", tmp_path / "home"
    for part in ("repos/" + cli.STORE + "/apps", "apps/" + cli.STORE):
        comp = c.runtipi_root / part / "wizard-tinfoil" / "docker-compose.yml"
        comp.parent.mkdir(parents=True)
        comp.write_text(COMPOSE)
    gen = c.runtipi_root / "app-data" / cli.STORE / "wizard-tinfoil" / "app.env"
    gen.parent.mkdir(parents=True)
    gen.write_text("APP_PORT=18804\nWIZARD_TRUSTED_HOSTS=\nWIZARD_OWNER_LOGINS=\n")   # what the box run showed
    c.home.mkdir()
    (c.home / "links.json").write_text(json.dumps({"state": "missing", "host": ""}))
    (c.home / "apps.json").write_text(json.dumps({"apps": [{"id": "wizard-ux", "provides": ["shell"],
                                                            "health": "http://127.0.0.1:8796/shell-health"}]}))
    (c.home / fresh_apps.STATE).write_text(json.dumps({"new_box": True, "due": ["wizard-tinfoil"],
                                                       "done": ["wizard-tinfoil"]}))
    monkeypatch.setattr(cli.alongside, "load", lambda h: None)
    state = {"host": tailnet}
    monkeypatch.setattr(links, "tailnet", lambda: {"state": "Running" if state["host"] else "missing",
                                                   "host": state["host"]})
    monkeypatch.setattr(links, "serve_status", lambda: {})
    monkeypatch.setattr(store_install, "owner_login", lambda: "owner@example.com" if state["host"] else "")
    monkeypatch.setattr(cli, "installed_ids", lambda rt: {"wizard-tinfoil", "wizard-ux"})
    restarted = []
    monkeypatch.setattr(cli, "recreate_apps", lambda c, rt, ids: restarted.extend(ids) or {i: "recreated" for i in ids})
    return c, state, restarted


def user_env(c):
    from wam.runtipi import read_env
    p = c.runtipi_root / "user-config" / cli.STORE / "wizard-tinfoil" / "app.env"
    return read_env(p) if p.exists() else {}


def test_tinfoil_gets_the_wizard_address_once_the_box_is_signed_in(tmp_path, monkeypatch):
    c, state, restarted = tinfoil_box(tmp_path, monkeypatch)
    assert cli.address_fresh_apps(c, rt=object()) == []   # not signed in yet: nothing to give, nothing restarted
    assert restarted == [] and user_env(c).get("WIZARD_TRUSTED_HOSTS", "") == ""
    state["host"] = HOST   # the owner opens the sign-in link, then runs the install command again
    assert cli.address_fresh_apps(c, rt=object()) == ["wizard-tinfoil"]
    env = user_env(c)
    assert env["WIZARD_TRUSTED_HOSTS"].split(",") == [f"{HOST}:8796", f"{HOST}:18804", HOST]
    assert env["WIZARD_TRUSTED_ORIGINS"].split(",") == [f"https://{HOST}:8796", f"https://{HOST}:18804"]
    assert env["WIZARD_OWNER_LOGINS"] == "owner@example.com"
    assert cli.address_fresh_apps(c, rt=object()) == [] and restarted == ["wizard-tinfoil"]   # once, not every run


def test_the_installer_rerun_and_wam_links_both_give_it(tmp_path, monkeypatch):
    c, state, restarted = tinfoil_box(tmp_path, monkeypatch, tailnet=HOST)
    monkeypatch.setattr(cli, "Config", lambda *a, **k: c)
    from wam import links
    monkeypatch.setattr(cli, "write_registry", lambda *a, **k: {"apps": []})
    monkeypatch.setattr(links, "registry_addresses", lambda home: {})
    monkeypatch.setattr(links, "publish", lambda *a, **k: {"errors": [], "published": []})
    monkeypatch.setattr(links, "describe", lambda res: "ok")
    c.runtipi = lambda: object()
    cli.main(["links"])
    assert restarted == ["wizard-tinfoil"] and HOST in user_env(c)["WIZARD_TRUSTED_HOSTS"]
    # bootstrap: the fresh-install step runs the same check on every installer run
    c2, state2, restarted2 = tinfoil_box(tmp_path / "b", monkeypatch, tailnet=HOST)
    out = cli.fresh_install_apps(c2, object(), {"wizard-ux", "wizard-tinfoil"})
    assert restarted2 == ["wizard-tinfoil"] and out == {"address_given": ["wizard-tinfoil"]}


def test_apps_the_owner_installed_themselves_are_not_touched(tmp_path, monkeypatch):
    c, state, restarted = tinfoil_box(tmp_path, monkeypatch, tailnet=HOST)
    (c.home / fresh_apps.STATE).write_text(json.dumps({"new_box": False, "due": [], "done": []}))
    assert cli.address_fresh_apps(c, rt=object()) == [] and restarted == [] and user_env(c) == {}


# WAM#1281: Messenger as a default app, switch wizard/messenger-default; try-wizard#308: on every new box.
MESSENGER = "humanitylabs-org/wizard-messenger"


def test_defaults_json_lists_messenger_for_every_new_box_with_its_switch_and_installer_setting():
    row = [r for r in fresh_apps.rows() if r["app"] == "messenger"]
    assert row == [{"app": "messenger", "repo": MESSENGER, "switch": "wizard/messenger-default",
                    "env": "WIZARD_MESSENGER_DEFAULT", "new_box": True,
                    "issues": ["humanitylabs-org/wizard-app-manager#1281", "humanitylabs-org/try-wizard#308"]}]
    assert [r["app"] for r in fresh_apps.new_box_defaults()] == ["messenger"]
    assert "messenger" not in slots.system_apps(json.loads(slots.DEFAULTS_FILE.read_text())["slots"])
    assert fresh_apps.switches() == {"wizard/messenger-default"}


def test_switch_off_a_fresh_install_still_gets_messenger_once(monkeypatch, tmp_path):
    """try-wizard#308 (Miguel): Messenger is preinstalled on every new Wizard, no switch or setting needed."""
    installed = set()
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [*DEFAULTS, "humanitylabs-org/wizard-tinfoil", MESSENGER] and "messenger" in installed
    assert json.loads((tmp_path / fresh_apps.STATE).read_text())["due"] == ["wizard-tinfoil", "messenger"]
    installed.discard("messenger")                        # the owner uninstalls it: never put back
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [] and "messenger" not in installed


def test_switch_off_a_failed_messenger_install_on_a_new_box_is_tried_again(monkeypatch, tmp_path):
    installed = set()
    out, _ = boot(monkeypatch, tmp_path, installed, fail=(MESSENGER,))
    assert out["failed"] == {} and list(out["fresh_install_apps"]["failed"]) == ["messenger"]
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [MESSENGER] and "messenger" in installed


def test_the_installer_setting_0_leaves_messenger_off_a_new_box(monkeypatch, tmp_path):
    """The Mac disk build: Messenger makes its own keys, so each Mac installs it at its first start instead."""
    monkeypatch.setenv("WIZARD_MESSENGER_DEFAULT", "0")
    installed = set()
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [*DEFAULTS, "humanitylabs-org/wizard-tinfoil"] and "messenger" not in installed
    assert json.loads((tmp_path / fresh_apps.STATE).read_text())["due"] == ["wizard-tinfoil"]
    monkeypatch.delenv("WIZARD_MESSENGER_DEFAULT")
    _, calls = boot(monkeypatch, tmp_path, installed)    # a later installer run (an update): still nothing
    assert calls == [] and "messenger" not in installed


def test_the_installer_setting_0_wins_over_a_switch_that_is_on(monkeypatch, tmp_path):
    """Codex P2: an image carrying a look.json with the switch on must still keep Messenger off when built with 0."""
    monkeypatch.setenv("WIZARD_MESSENGER_DEFAULT", "0")
    ON.add("wizard/messenger-default")
    installed = set()
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert MESSENGER not in calls and "messenger" not in installed


def test_a_box_decided_before_messenger_was_a_new_box_default_gets_nothing(monkeypatch, tmp_path):
    """A box whose fresh-install record was written before this change (Tinfoil only) is not a new box any more."""
    installed = set(DEFAULTS) | {"wizard-tinfoil"}
    (tmp_path / fresh_apps.STATE).write_text(json.dumps({"new_box": True, "due": ["wizard-tinfoil"],
                                                         "done": ["wizard-tinfoil"]}))
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [] and "messenger" not in installed


def test_the_installer_setting_puts_messenger_on_a_fresh_box_after_tinfoil(monkeypatch, tmp_path):
    monkeypatch.setenv("WIZARD_MESSENGER_DEFAULT", "1")
    installed = set()
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [*DEFAULTS, "humanitylabs-org/wizard-tinfoil", MESSENGER]
    assert out["fresh_install_apps"] == {"installed": ["wizard-tinfoil", "messenger"], "failed": {}}
    assert out["failed"] == {}
    # an update reruns the installer (setting gone or not): an owner's uninstall holds
    installed.discard("messenger")
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [] and "messenger" not in installed


def test_a_failed_messenger_install_is_a_note_and_is_tried_again(monkeypatch, tmp_path):
    monkeypatch.setenv("WIZARD_MESSENGER_DEFAULT", "1")
    installed = set()
    out, calls = boot(monkeypatch, tmp_path, installed, fail=(MESSENGER,))
    assert out["failed"] == {} and list(out["fresh_install_apps"]["failed"]) == ["messenger"]
    out, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [MESSENGER] and "messenger" in installed


def test_the_next_installer_run_retries_it_without_the_setting(monkeypatch, tmp_path):
    """Codex P2: the setting is only in the first install's environment; a Stable box can't turn the box switch on."""
    monkeypatch.setenv("WIZARD_MESSENGER_DEFAULT", "1")
    installed = set()
    boot(monkeypatch, tmp_path, installed, fail=(MESSENGER,))
    monkeypatch.delenv("WIZARD_MESSENGER_DEFAULT")
    out, calls = boot(monkeypatch, tmp_path, installed)   # a later update reruns the installer, no setting
    assert calls == [MESSENGER] and "messenger" in installed
    assert out["fresh_install_apps"] == {"installed": ["messenger"], "failed": {}}


def test_the_box_switch_gives_a_box_that_already_runs_wizard_messenger_once(monkeypatch, tmp_path):
    installed = set(DEFAULTS)
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == []                                    # switch off: an old box gets nothing
    ON.add("wizard/messenger-default")                    # the owner turns it on (For testers)
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [MESSENGER] and "messenger" in installed
    installed.discard("messenger")
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == []                                    # uninstalled: never put back


def test_messenger_already_installed_is_left_alone(monkeypatch, tmp_path):
    ON.add("wizard/messenger-default")
    installed = set(DEFAULTS) | {"messenger"}
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == []
    assert "messenger" in json.loads((tmp_path / fresh_apps.STATE).read_text())["done"]


def test_switched_off_again_before_it_installed_installs_nothing(monkeypatch, tmp_path):
    ON.add("wizard/messenger-default")
    installed = set(DEFAULTS)
    boot(monkeypatch, tmp_path, installed, fail=(MESSENGER,))   # due, not installed
    ON.clear()
    _, calls = boot(monkeypatch, tmp_path, installed)
    assert calls == [] and "messenger" not in installed


def test_the_hourly_tick_and_wam_fresh_apps_act_only_when_the_switch_is_on(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(cli, "fresh_install_apps", lambda c, rt, before: ran.append(before) or {"installed": []})
    c = SimpleNamespace(runtipi=lambda: None, home=tmp_path)
    assert cli.fresh_apps_now(c, only_switched=True) is None and ran == []
    ON.add("wizard/messenger-default")
    assert cli.fresh_apps_now(c, only_switched=True) == {"installed": []} and ran == [None]


def test_turning_the_switch_on_starts_the_install_at_once(monkeypatch, tmp_path):
    from wam import feature_switches
    started = []
    monkeypatch.setattr(fresh_apps, "spawn", lambda home=None: started.append(home))
    feature_switches._after_switch("wizard/messenger-default", tmp_path)
    feature_switches._after_switch("wizard/other", tmp_path)
    assert started == [tmp_path]


def test_spawn_runs_wam_fresh_apps_switched_detached(tmp_path):
    seen = []
    assert fresh_apps.spawn(tmp_path, popen=lambda a, **k: seen.append((a, k))) == "started"
    assert seen[0][0][-3:] == ["wam", "fresh-apps", "--switched"] and seen[0][1]["start_new_session"] is True
