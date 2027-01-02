"""Box overrides written by hand are retired by the update (wizard-os#805)."""
import json
from pathlib import Path

import pytest

from wam import hand_overrides as ho

STORE = "wizardapps"


class FakeRt:
    def __init__(self, installed=(), status="running"):
        self.rows = [{"app": {"appName": a, "appStoreSlug": STORE, "status": "running"}} for a in installed]
        self.status = status
        self.calls = []

    def installed(self):
        return self.rows

    def app(self, urn):
        return {"app": {"status": self.status}}

    def stop(self, urn):
        self.calls.append(("stop", urn))
        self.status = "stopped"

    def wait_status(self, urn, want, timeout=0):
        return self.status

    def start(self, urn):
        self.calls.append(("start", urn))
        self.status = "running"


def _override(root, app, text):
    p = ho.override_path(root, STORE, app)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def _asides(p):
    return sorted(x.name for x in p.parent.iterdir() if x.name.startswith("docker-compose.yml.hand-"))


SHELL = """# Lock the shell down on the backup box: no Hermes home, no chat database read
services:
  wizard-shell:
    volumes: !override
      - /dev/null:/hermes/.keep:ro
"""


def test_the_bundle_override_moves_aside_when_the_bundle_is_not_installed(tmp_path):
    p = _override(tmp_path, "wizard-shell", SHELL)
    out = ho.retire(tmp_path, STORE, FakeRt(installed=["wizard-ux", "hermes-agent"]), tmp_path / "home")
    assert not p.exists()
    assert [r["app"] for r in out] == ["wizard-shell"]
    (kept,) = _asides(p)
    assert (p.parent / kept).read_text() == SHELL   # nothing lost: put it back to undo
    hist = json.loads((tmp_path / "home" / ho.STATE_FILE).read_text())
    assert hist[-1]["steps"][0]["moved_aside"].endswith(kept)


def test_the_bundle_override_stays_while_the_bundle_is_installed(tmp_path):
    p = _override(tmp_path, "wizard-shell", SHELL)
    assert ho.retire(tmp_path, STORE, FakeRt(installed=["wizard-shell"])) == []
    assert p.read_text() == SHELL


def test_unreadable_installed_list_never_moves_the_bundle_override(tmp_path):
    p = _override(tmp_path, "wizard-shell", SHELL)

    class Broken(FakeRt):
        def installed(self):
            raise OSError("runtipi down")
    out = ho.retire(tmp_path, STORE, Broken())
    assert p.read_text() == SHELL
    assert out[0]["skipped"].startswith("installed apps not readable")


AGENT = """services:
  hermes-agent-engine:
    ports:
      - 127.0.0.1:18642:8642
      - "127.0.0.1:9119:9119"
    volumes:
      - type: bind
        source: /srv/runtipi/app-data/wizardapps/wizard-agent-service/data/wizard-os/skills
        target: /opt/wizard-os/skills
        read_only: true
    networks: !override
      - wizard-core
"""


def test_the_published_hermes_api_port_is_removed_and_everything_else_kept(tmp_path):
    p = _override(tmp_path, "hermes-agent", AGENT)
    out = ho.retire(tmp_path, STORE, FakeRt(installed=["hermes-agent"]))
    assert out[0]["removed_ports"] == ["hermes-agent-engine: 127.0.0.1:18642:8642"]
    from wam.network import load_yaml
    svc = load_yaml(p.read_text())["services"]["hermes-agent-engine"]
    assert svc["ports"] == ["127.0.0.1:9119:9119"]
    assert svc["volumes"][0]["target"] == "/opt/wizard-os/skills"
    assert "!override" in p.read_text()            # the App Manager's network block keeps its tag
    (kept,) = _asides(p)
    assert (p.parent / kept).read_text() == AGENT
    assert ho.retire(tmp_path, STORE, FakeRt(installed=["hermes-agent"])) == []   # once


def test_a_tagged_port_list_is_cleaned_and_keeps_its_tag(tmp_path):
    p = _override(tmp_path, "hermes-agent",
                  "services:\n  hermes-agent-engine:\n    ports: !override\n      - 127.0.0.1:18642:8642\n"
                  "    volumes:\n      - /x:/y\n")
    (out,) = ho.retire(tmp_path, STORE, FakeRt())
    assert out["removed_ports"] == ["hermes-agent-engine: 127.0.0.1:18642:8642"]
    assert "ports: !override []" in p.read_text()


@pytest.mark.parametrize("entry", ["18642:8642", "8642", "127.0.0.1:18642:8642/tcp",
                                   "{target: 8642, published: '18642', host_ip: 127.0.0.1}"])
def test_every_form_of_the_api_port_counts(tmp_path, entry):
    p = _override(tmp_path, "hermes-agent", f"services:\n  hermes-agent-engine:\n    ports:\n      - {entry}\n")
    out = ho.retire(tmp_path, STORE, FakeRt())
    assert out[0]["app"] == "hermes-agent"
    assert not p.exists() and len(_asides(p)) == 1   # nothing else was in it: the whole file goes aside


def test_an_agent_override_without_the_api_port_is_untouched(tmp_path):
    text = "services:\n  hermes-agent-engine:\n    ports: !reset []\n"
    p = _override(tmp_path, "hermes-agent", text)
    assert ho.retire(tmp_path, STORE, FakeRt()) == []
    assert p.read_text() == text and _asides(p) == []


def _box(tmp_path, override):
    ledger = tmp_path / "home" / "marketplace"
    (ledger / "chats").mkdir(parents=True)
    (ledger / "ledger.json").write_text('{"items": [{"id": "a"}]}')
    (ledger / "ledger.lock").write_text("")
    (ledger / "chats" / "c1.json").write_text("[]")
    root = tmp_path / "runtipi"
    p = _override(root, "second-hand", override.replace("@HOST@", str(ledger)))
    return root, ledger, p


SECOND = """services:
  second-hand:
    environment:
      LEDGER_DIR: /ledger
      KEEP: '1'
    volumes:
      - @HOST@:/ledger
      - /etc/localtime:/etc/localtime:ro
"""


def test_second_hand_gets_its_own_ledger_and_host_scripts_keep_working(tmp_path):
    root, ledger, p = _box(tmp_path, SECOND)
    rt = FakeRt(installed=["second-hand"])
    (out,) = ho.retire(root, STORE, rt, tmp_path / "state")
    own = root / "app-data" / STORE / "second-hand" / "data" / "private" / "ledger"
    assert out["moved"] is True and out["to"] == str(own)
    assert json.loads((own / "ledger.json").read_text()) == {"items": [{"id": "a"}]}
    assert (own / "chats" / "c1.json").is_file()
    assert ledger.is_symlink() and ledger.resolve() == own.resolve()   # the host path still reaches the ledger
    assert Path(out["host_folder_kept_as"]).is_dir()                   # the original folder, kept
    from wam.network import load_yaml
    svc = load_yaml(p.read_text())["services"]["second-hand"]
    assert svc["volumes"] == ["/etc/localtime:/etc/localtime:ro"]
    assert svc["environment"] == {"KEEP": "1"}                         # LEDGER_DIR goes: the app's default is it
    assert rt.calls == [("stop", "second-hand:wizardapps"), ("start", "second-hand:wizardapps")]
    # one lock for the app and the host scripts across the switch: the same inode as the original's
    kept_lock = Path(out["host_folder_kept_as"]) / "ledger.lock"
    assert (own / "ledger.lock").stat().st_ino == kept_lock.stat().st_ino
    assert ho.retire(root, STORE, FakeRt(installed=["second-hand"])) == []   # once


def test_second_hand_mount_over_the_default_ledger_moves_the_whole_file_aside(tmp_path):
    root, ledger, p = _box(tmp_path, "services:\n  second-hand:\n    volumes:\n      - @HOST@:/data/private/ledger:rw\n")
    rt = FakeRt(status="stopped")
    (out,) = ho.retire(root, STORE, rt)
    assert out["moved"] is True and "moved_aside" in out and not p.exists()
    assert rt.calls == []    # a stopped app stays stopped


def test_second_hand_never_overwrites_a_ledger_it_already_has(tmp_path):
    root, ledger, p = _box(tmp_path, SECOND)
    own = root / "app-data" / STORE / "second-hand" / "data" / "private" / "ledger"
    own.mkdir(parents=True)
    (own / "ledger.json").write_text("{}")
    rt = FakeRt()
    (out,) = ho.retire(root, STORE, rt)
    assert "skipped" in out and rt.calls == []
    assert ledger.is_dir() and not ledger.is_symlink() and (own / "ledger.json").read_text() == "{}"
    assert _asides(p) == []


def test_second_hand_failure_puts_everything_back(tmp_path, monkeypatch):
    root, ledger, p = _box(tmp_path, SECOND)
    before = p.read_text()
    real = ho._rewrite

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(ho, "_rewrite", boom)
    rt = FakeRt()
    (out,) = ho.retire(root, STORE, rt)
    monkeypatch.setattr(ho, "_rewrite", real)
    assert out["rolled_back"] is True and "disk full" in out["error"]
    assert ledger.is_dir() and not ledger.is_symlink() and (ledger / "ledger.json").is_file()
    assert not (root / "app-data" / STORE / "second-hand" / "data" / "private" / "ledger").exists()
    assert not list(ledger.parent.glob("*.moved-to-second-hand-*"))
    assert p.read_text() == before
    assert rt.calls[-1] == ("start", "second-hand:wizardapps")


def test_second_hand_that_will_not_stop_is_left_alone(tmp_path):
    root, ledger, p = _box(tmp_path, SECOND)

    class Stuck(FakeRt):
        def wait_status(self, urn, want, timeout=0):
            return "stopping"
    rt = Stuck()
    (out,) = ho.retire(root, STORE, rt)
    assert "could not stop" in out["error"]
    assert ledger.is_dir() and not ledger.is_symlink()


def test_dry_run_changes_nothing(tmp_path):
    root, ledger, p = _box(tmp_path, SECOND)
    _override(root, "hermes-agent", AGENT)
    _override(root, "wizard-shell", SHELL)
    out = ho.retire(root, STORE, FakeRt(), tmp_path / "state", dry_run=True)
    assert [r["app"] for r in out] == ["wizard-shell", "hermes-agent", "second-hand"]
    assert all("would" in r for r in out)
    assert ledger.is_dir() and not ledger.is_symlink()
    assert not (tmp_path / "state").exists()


def test_a_broken_override_is_reported_and_kept(tmp_path):
    p = _override(tmp_path, "hermes-agent", "services: [unclosed\n")
    (out,) = ho.retire(tmp_path, STORE, FakeRt())
    assert "does not parse" in out["error"] and p.read_text() == "services: [unclosed\n"


def test_bootstrap_runs_the_step_before_the_release_moves_apps():
    from wam import cli
    src = Path(cli.__file__).read_text()
    assert src.index("hand = hand_overrides_step(c, rt)") < src.index("updated = release_updates(c, rt, failed)")


def test_the_step_never_fails_the_installer(monkeypatch):
    from types import SimpleNamespace
    from wam import cli, hand_overrides

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(hand_overrides, "retire", boom)
    assert cli.hand_overrides_step(SimpleNamespace(runtipi_root=Path("/nonexistent"), home=None), FakeRt()) == []


@pytest.mark.parametrize("status", ["starting", "updating", "stopping", None])
def test_second_hand_is_only_moved_at_rest(tmp_path, status):
    root, ledger, p = _box(tmp_path, SECOND)
    rt = FakeRt(status=status)
    (out,) = ho.retire(root, STORE, rt)
    assert "next update" in out["skipped"] and rt.calls == []
    assert ledger.is_dir() and not ledger.is_symlink() and _asides(p) == []


def _own(root):
    return root / "app-data" / STORE / "second-hand" / "data" / "private" / "ledger"


def test_a_root_owned_ledger_folder_is_filled_without_touching_the_folder_itself(tmp_path, monkeypatch):
    """Real box: the hand mount made Docker create data/private/ledger as root (777 after Runtipi's walk); wam
    can add files in it but can't chmod/utime it, which made copytree(dirs_exist_ok=True) fail."""
    import shutil
    root, ledger, p = _box(tmp_path, SECOND.replace("/ledger\n", "/data/private/ledger\n")
                           .replace("LEDGER_DIR: /ledger", "LEDGER_DIR: /data/private/ledger"))
    own = _own(root)
    own.mkdir(parents=True)
    real = shutil.copystat

    def copystat(src, dst, **k):
        if Path(dst) == own:
            raise PermissionError(1, "Operation not permitted", str(dst))
        return real(src, dst, **k)
    monkeypatch.setattr(shutil, "copystat", copystat)
    real_chmod = ho.os.chmod

    def chmod(path, mode, **k):
        if Path(path) == own:
            raise PermissionError(1, "Operation not permitted", str(path))
        return real_chmod(path, mode, **k)
    monkeypatch.setattr(ho.os, "chmod", chmod)
    monkeypatch.setattr(ho, "_app_uid", lambda *a: -1)   # wam's uid differs from the app's: the copy is opened up
    (out,) = ho.retire(root, STORE, FakeRt())
    assert out.get("moved") is True, out
    assert (own / "ledger.json").is_file() and ledger.is_symlink()


def test_a_ledger_folder_wam_cannot_write_is_opened_as_root_first(tmp_path, monkeypatch):
    root, ledger, p = _box(tmp_path, SECOND)
    own = _own(root)
    own.mkdir(parents=True)
    own.chmod(0o555)
    opened = []

    def open_as_root(runtipi_root, dest):
        opened.append(dest)
        dest.chmod(0o777)
    monkeypatch.setattr(ho, "_open_as_root", open_as_root)
    (out,) = ho.retire(root, STORE, FakeRt())
    assert opened == [own] and out.get("moved") is True, out


def test_a_ledger_folder_that_stays_closed_is_skipped_untouched(tmp_path, monkeypatch):
    root, ledger, p = _box(tmp_path, SECOND)
    own = _own(root)
    own.mkdir(parents=True)
    own.chmod(0o555)

    def no_docker(runtipi_root, dest):
        raise RuntimeError("no runtipi container")
    monkeypatch.setattr(ho, "_open_as_root", no_docker)
    rt = FakeRt()
    (out,) = ho.retire(root, STORE, rt)
    own.chmod(0o755)
    assert "not writable" in out["skipped"] and rt.calls == []
    assert ledger.is_dir() and not ledger.is_symlink() and _asides(p) == []


# ---------------------------------------------------------------- #1582: every other hand-written override is listed

NOTIFY = """services:
  notifications:
    command: python /front/front.py
    volumes:
      - ${APP_DATA_DIR}/front:/front
"""

WAM_ONLY = """# App networks: the block marked x-wizard-networks is written by wam (`wam network reconcile`).
services:
  messenger:
    networks: !override
      - wizard-messenger
    environment:
      WIZARD_BOUNDARY: "1"
    volumes:
      - /h/.wizard-os/token:/run/wizard/token:ro
      - {type: bind, source: /h/files, target: /files/shared}
    labels:
      runtipi.managed: "false"
networks:
  wizard-messenger:
    external: true
x-wizard-networks:
  services: [messenger]
  networks: [wizard-messenger]
x-wizard-browser-boundary:
  service: messenger
  environment: [WIZARD_BOUNDARY]
  volumes: ["/h/.wizard-os/token:/run/wizard/token:ro"]
x-wizard-shares:
  services: {messenger: [/files/shared]}
x-wizard-jobs:
  services: [messenger]
"""


def test_a_command_override_running_code_from_app_data_is_listed_as_serious(tmp_path):
    front = tmp_path / "app-data" / STORE / "notifications" / "front"
    front.mkdir(parents=True)
    (front / "front.py").write_text("print('old')\n")
    p = _override(tmp_path, "notifications", NOTIFY)
    before = p.read_text()
    (row,) = ho.report(tmp_path, STORE)
    assert row["app"] == "notifications" and row["file"] == str(p) and row["serious"] is True
    assert any("replaces command (python /front/front.py)" in r for r in row["reasons"])
    assert any("mounts code from app-data (${APP_DATA_DIR}/front) at /front" in r for r in row["reasons"])
    assert row["hand_written"] == ["services.notifications.command", "services.notifications.volumes"]
    assert p.read_text() == before and _asides(p) == []   # reported only, never changed
    name, ok, detail = ho.doctor_row(tmp_path, STORE)
    assert ok is False and "replaces command" in detail and str(p) in detail


def test_mounts_over_the_shipped_source_or_of_a_code_file_are_serious(tmp_path):
    code = tmp_path / "hand" / "server.js"
    code.parent.mkdir()
    code.write_text("//")
    _override(tmp_path, "calendar", f"services:\n  calendar:\n    volumes:\n      - /home/x/calendar:/app\n"
                                    f"      - {code}:/srv/server.js:ro\n")
    (row,) = ho.report(tmp_path, STORE)
    assert row["serious"] is True
    assert any("over the shipped source at /app" in r for r in row["reasons"])
    assert any(f"mounts the code file {code}" in r for r in row["reasons"])


def test_a_hand_setting_that_keeps_the_released_code_is_listed_but_not_serious(tmp_path):
    data = tmp_path / "app-data" / STORE / "music" / "data"
    data.mkdir(parents=True)
    (data / "song.mp3").write_text("x")
    _override(tmp_path, "music", "services:\n  music:\n    environment:\n      LOG_LEVEL: debug\n"
                                 "    volumes:\n      - ${APP_DATA_DIR}/data:/music\n")
    (row,) = ho.report(tmp_path, STORE)
    assert row["serious"] is False and row["hand_written"] == ["services.music.environment", "services.music.volumes"]
    assert ho.doctor_row(tmp_path, STORE)[1] is None


def test_what_the_app_manager_writes_itself_is_not_listed(tmp_path):
    _override(tmp_path, "messenger", WAM_ONLY)
    _override(tmp_path, "wizard-ux", "# Written by wam (alongside mode): the Wizard shell (UX only)\nservices:\n"
                                     "  wizard-ux:\n    image: ghcr.io/a/b:1\n    network_mode: host\n")
    _override(tmp_path, "hermes-agent", "services:\n  hermes-agent-engine:\n    volumes:\n"
                                        "      - {type: bind, source: /s, target: /opt/wizard-os/skills}\n"
                                        "      - {type: bind, source: /m/a, target: /opt/wizard-files/a}\n"
                                        "      - {type: bind, source: /m/Inbox, target: /media/Inbox, read_only: true}\n"
                                        "    environment:\n      WIZARD_FILES_ROOT: /opt/wizard-files\n")
    _override(tmp_path, "claude", "# Claude login: written by wam (alongside).\nservices:\n  claude:\n"
                                  "    volumes: ['/h/.claude:/claude']\n    user: '1000:1000'\n"
                                  "x-wizard-claude-login: {folder: /h/.claude, user: '1000:1000', services: [claude]}\n")
    assert ho.report(tmp_path, STORE) == []
    assert ho.doctor_row(tmp_path, STORE)[1] is True


AGENT_LOGIN = """{"services": {"agent-phil": {
    "volumes": ["/h/.wizard-os/builder:/opt/wizard-builder:ro", "claude-login-1000:/run/claude-login:ro"],
    "environment": {"CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "/run/claude-login"},
    "depends_on": ["agent-phil-claude-login"]},
  "agent-phil-claude-login": {"image": "ghcr.io/a/hermes:1", "entrypoint": ["python"], "command": ["-c", "pass"],
    "volumes": [{"type": "volume", "source": "claude-app-login", "target": "/claude-app", "read_only": true},
                "claude-login-1000:/run/login"]}},
 "volumes": {"claude-app-login": {"external": true, "name": "wizard-ai-accounts-claude"},
             "claude-login-1000": {"driver": "local"}},
 "x-wizard-agent-claude-login": {"service": "agent-phil",
    "environment": ["CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR"], "volumes": ["claude-login-1000:/run/claude-login:ro"],
    "seeder": "agent-phil-claude-login", "logins": ["claude-app-login", "claude-login-1000"]}}"""


def test_a_claude_agents_sign_in_container_is_not_hand_written(tmp_path):
    """wizard-agent-service#1092: taken out by an update, the agent would lose its Claude sign-in."""
    p = _override(tmp_path, "agent-phil", AGENT_LOGIN)
    assert ho.report(tmp_path, STORE) == []
    assert ho.without_hand_part(p, tmp_path, STORE, "agent-phil") is None
    _override(tmp_path, "agent-phil", AGENT_LOGIN.replace('"depends_on"', '"command": ["sh", "/hack.sh"], "depends_on"'))
    (row,) = ho.report(tmp_path, STORE)
    assert row["serious"] is True and row["hand_written"] == ["services.agent-phil.command"]
    kept, hand = ho.without_hand_part(p, tmp_path, STORE, "agent-phil")
    assert hand == {"services": {"agent-phil": {"command": ["sh", "/hack.sh"]}}}
    assert kept["services"]["agent-phil-claude-login"]["command"] == ["-c", "pass"]


def test_a_hand_edit_beside_the_app_managers_blocks_is_still_listed(tmp_path):
    _override(tmp_path, "messenger", WAM_ONLY.replace("    labels:", "    entrypoint: [sh, /hack.sh]\n    labels:"))
    _override(tmp_path, "wizard-ux", "# Written by wam (alongside mode)\nservices:\n  wizard-ux:\n"
                                     "    command: node /old/server.js\n")
    rows = ho.report(tmp_path, STORE)
    assert [(r["app"], r["serious"]) for r in rows] == [("messenger", True), ("wizard-ux", True)]
    assert rows[0]["hand_written"] == ["services.messenger.entrypoint"]


def test_no_overrides_is_an_empty_list(tmp_path):
    assert ho.report(tmp_path, STORE) == []
    (tmp_path / "user-config" / STORE / "notes").mkdir(parents=True)   # an app folder with only app.env
    assert ho.report(tmp_path, STORE) == []


def test_an_unreadable_override_is_named_not_hidden(tmp_path):
    _override(tmp_path, "photos", "services: [oops\n")
    (row,) = ho.report(tmp_path, STORE)
    assert row["app"] == "photos" and row["serious"] is None and "does not parse" in row["reasons"][0]


def test_the_command_lists_reported_overrides_after_what_it_retires(tmp_path):
    from types import SimpleNamespace
    from wam import cli
    _override(tmp_path, "wizard-shell", SHELL)
    _override(tmp_path, "notifications", NOTIFY)
    c = SimpleNamespace(runtipi_root=tmp_path, home=tmp_path / "home")
    out = cli.hand_overrides_step(c, FakeRt(installed=["wizard-ux"]), dry_run=True)
    assert [r["app"] for r in out] == ["wizard-shell", "notifications"]   # the bundle is named once, as retired
    assert out[1]["serious"] is True
