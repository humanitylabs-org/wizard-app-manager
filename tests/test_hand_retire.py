"""On a standard box the update retires every hand-written app override the app runs without (#1919)."""
import json
from types import SimpleNamespace

import pytest

from wam import app_updates, cli, hand_overrides as ho, hand_retire as hr
from wam.network import load_yaml

STORE = "wizardapps"
TG = """services:
  tg-style:
    command: ["python", "-c", "import runpy; runpy.run_path('/hand/server.py')"]
    volumes:
      - ${APP_DATA_DIR}/hand:/hand:ro
"""
NETS = """networks:
  wizard-app-tg-style:
    external: true
x-wizard-networks:
  services: [tg-style]
  networks: [wizard-app-tg-style]
"""
BOTH = TG + "    networks: !override\n      wizard-app-tg-style: {gw_priority: 1}\n" + NETS


class Box:
    """A fake Runtipi whose apps run whatever `works` says about the override file of the moment."""

    def __init__(self, root, monkeypatch):
        self.root, self.home, self.apps, self.calls = root, root / "home", {}, []
        self.works = lambda app, text: True
        self.c = SimpleNamespace(runtipi_root=root, home=self.home, runtipi=lambda: self)
        monkeypatch.setattr(cli, "app_lifecycle", self.lifecycle)
        monkeypatch.setattr(app_updates, "_containers", self.states)
        monkeypatch.setattr(app_updates, "baseline", lambda *a: True)
        monkeypatch.setattr(app_updates, "verify", lambda c, rt, urn, app, res, before: None if self.up(app) else
                            "its health check fails (http://x)")
        monkeypatch.setattr(hr, "_container_trouble", lambda urn: None)

    def add(self, app, text, status="running"):
        p = ho.override_path(self.root, STORE, app)
        p.parent.mkdir(parents=True)
        p.write_text(text)
        if status:
            self.apps[app] = status
            d = self.root / "apps" / STORE / app
            d.mkdir(parents=True)
            (d / "config.json").write_text('{"tipi_version": 1}')
        return p

    def up(self, app):
        p = ho.override_path(self.root, STORE, app)
        return self.works(app, p.read_text() if p.exists() else "")

    def states(self, urn):
        app = urn.split(":")[0]
        return ["exited"] if self.apps[app] == "stopped" else ["running" if self.up(app) else "restarting"]

    def installed(self):
        return [{"app": {"appName": a, "appStoreSlug": STORE}} for a in self.apps]

    def app(self, urn):
        return {"app": {"status": self.apps.get(urn.split(":")[0])}}

    def lifecycle(self, c, verb, urn):
        self.calls.append((verb, urn.split(":")[0]))
        self.apps[urn.split(":")[0]] = "running"
        return {"status": "running"}

    def run(self, **kw):
        return hr.retire(self.c, self, STORE, **kw)


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Box(tmp_path, monkeypatch)
    hand = tmp_path / "app-data" / STORE / "tg-style" / "hand"
    hand.mkdir(parents=True)
    (hand / "server.py").write_text("print('hand')\n")
    return b


def _asides(p):
    return [x for x in p.parent.iterdir() if ".hand-" in x.name]


def test_a_code_override_is_retired_and_the_app_restarted(box):
    p = box.add("tg-style", TG)
    assert ho.doctor_row(box.root, STORE, box.home)[1] is False
    (row,) = box.run()
    assert row["retired"] and row["app_is"] == "running its released version" and not p.exists()
    assert [a.read_text() for a in _asides(p)] == [TG]
    assert box.calls == [("restart", "tg-style")]
    assert ho.doctor_row(box.root, STORE, box.home)[1] is True
    (entry,) = json.loads((box.home / ho.STATE_FILE).read_text())
    assert entry["steps"][0]["app"] == "tg-style" and entry["steps"][0]["original"] == str(_asides(p)[0])
    assert not (box.home / hr.KEPT_FILE).exists() and box.run() == []


def test_the_app_managers_own_lines_stay(box):
    p = box.add("tg-style", BOTH)
    assert box.run()[0]["retired"]
    want = load_yaml("services:\n  tg-style:\n    networks: !override\n      wizard-app-tg-style: {gw_priority: 1}\n"
                     + NETS)
    got = load_yaml(p.read_text())
    assert got["services"]["tg-style"].keys() == {"networks"}
    assert got["services"]["tg-style"]["networks"].value == want["services"]["tg-style"]["networks"].value
    assert (got["networks"], got["x-wizard-networks"]) == (want["networks"], want["x-wizard-networks"])


def test_an_app_that_cannot_run_without_it_keeps_it_and_is_not_tried_again(box):
    p = box.add("tg-style", TG)
    box.works = lambda app, text: "command" in text
    (row,) = box.run()
    assert row["put_back"] and "health check fails" in row["kept"]
    assert p.read_text() == TG and _asides(p) == []
    assert box.calls == [("restart", "tg-style")] * 2
    assert box.run() == [] and len(box.calls) == 2   # the next update does not restart it for the same answer
    _, ok, text = ho.doctor_row(box.root, STORE, box.home)
    assert ok is False and "kept: without it its health check fails" in text
    # a new version of the app is a new chance
    (box.root / "apps" / STORE / "tg-style" / "config.json").write_text('{"tipi_version": 2}')
    box.works = lambda app, text: True
    assert box.run()[0]["retired"] and not p.exists() and not (box.home / hr.KEPT_FILE).exists()


def test_an_app_that_could_not_be_restarted_gets_its_file_back_and_is_tried_next_time(box, monkeypatch):
    p = box.add("tg-style", TG)

    def busy(*a):
        raise RuntimeError("already has an active job")
    monkeypatch.setattr(cli, "app_lifecycle", busy)
    assert "could not be restarted" in box.run()[0]["kept"] and p.read_text() == TG
    monkeypatch.setattr(cli, "app_lifecycle", box.lifecycle)
    assert box.run()[0]["retired"]


def test_a_stopped_app_is_not_started_and_a_crashing_one_is(box):
    box.add("tg-style", TG, status="stopped")
    box.works = lambda app, text: False   # nothing runs
    assert box.run()[0]["app_is"].startswith("stopped") and box.calls == []
    q = box.add("notes", "services:\n  notes:\n    command: sh /gone.sh\n")
    box.works = lambda app, text: "command" not in text
    assert box.run()[0]["retired"] and not q.exists() and box.calls == [("restart", "notes")]


@pytest.mark.parametrize("status", ["starting", "updating"])
def test_an_app_that_is_busy_waits_for_the_next_update(box, status):
    p = box.add("tg-style", TG, status=status)
    assert "next update" in box.run()[0]["skipped"] and p.read_text() == TG


def test_an_uninstalled_apps_leftover_is_moved_aside(box):
    p = box.add("tg-style", TG, status=None)
    assert box.run()[0]["app_is"] == "not installed" and not p.exists() and box.calls == []


def test_the_owners_own_files_stay_visible_to_the_app(box):
    photos = box.root / "photos"
    photos.mkdir()
    (photos / "a.jpg").write_text("x")
    text = f"services:\n  photos:\n    environment: {{DIR: /mine}}\n    volumes: ['{photos}:/mine:ro']\n"
    p = box.add("photos", text)
    assert box.run() == [] and p.read_text() == text and box.calls == []
    _, ok, detail = ho.doctor_row(box.root, STORE, box.home)
    assert ok is None and str(photos) in detail
    p.write_text(text + "    command: python /old.py\n")   # only what replaces the code goes
    assert box.run()[0]["retired"] and load_yaml(p.read_text()) == load_yaml(text)


def test_settings_devices_and_empty_folders_are_not_the_owners_files(box):
    (box.root / "empty").mkdir()
    p = box.add("notes", "services:\n  notes:\n    environment: {LOG_LEVEL: debug}\n    volumes:\n"
                f"      - /dev/null:/x\n      - {box.root}/empty:/y\n      - {box.root}/gone:/z\n")
    assert box.run()[0]["retired"] and not p.exists()


def test_a_run_that_was_cut_off_is_finished_by_the_next(box, monkeypatch):
    p = box.add("tg-style", TG)
    monkeypatch.setattr(cli, "app_lifecycle", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        box.run()
    assert not p.exists()
    monkeypatch.setattr(cli, "app_lifecycle", box.lifecycle)
    box.works = lambda app, text: "command" in text
    assert box.run()[0]["put_back"] and p.read_text() == TG
    assert json.loads((box.home / hr.KEPT_FILE).read_text())["pending"] == {}


def test_alongside_boxes_and_the_owners_own_shell_are_left_alone(box, monkeypatch):
    p = box.add("wizard-ux", "services:\n  wizard-ux:\n    image: sha256:abc\n    pull_policy: never\n")
    (box.home / "bin").mkdir(parents=True)
    (box.home / "bin/my-release").write_text("")
    (box.home / "my-release.status").write_text("")
    assert box.run() == [] and p.exists()
    q = box.add("tg-style", TG)
    from wam import alongside
    alongside.state_path(box.home).write_text('{"mode": "alongside"}')
    assert box.run() == [] and q.exists()
    assert ho.report(box.root, STORE, home=box.home)[0]["left"] == ho.LEFT


def test_the_mac_setups_own_lines_are_left_alone(box, monkeypatch):
    from wam import browser_boundary
    monkeypatch.setattr(browser_boundary, "mac_guest", lambda: True)
    p = box.add("hermes-agent", "services:\n  hermes-agent-engine:\n    image: ghcr.io/a/slim:1\n")
    q = box.add("tg-style", TG)
    assert [r["app"] for r in box.run()] == ["tg-style"] and p.exists() and not q.exists()


def test_a_file_that_does_not_parse_goes_only_when_it_is_all_by_hand(box):
    p = box.add("photos", "services: [oops\n")
    q = box.add("notes", "services: [oops\nx-wizard-networks: {}\n")
    assert [r["app"] for r in box.run()] == ["photos"] and not p.exists() and q.exists()


def test_the_step_dry_runs_and_leaves_an_unfinished_known_step_alone(box, monkeypatch):
    p = box.add("tg-style", TG)
    ledger = box.root / "ledger"
    ledger.mkdir()
    (ledger / "ledger.json").write_text("{}")
    q = box.add("second-hand", f"services:\n  second-hand:\n    command: x\n    volumes:\n"
                f"      - {ledger}:/data/private/ledger\n", status="updating")
    (dry,) = [r for r in cli.hand_overrides_step(box.c, box, dry_run=True) if r["app"] == "tg-style"]
    assert "would" in dry and dry["serious"] is True and p.exists() and box.calls == []
    before = q.read_text()
    rows = cli.hand_overrides_step(box.c, box)
    assert not p.exists() and q.read_text() == before and {r["app"] for r in rows} == {"tg-style", "second-hand"}


def test_a_root_owned_user_config_is_changed_through_the_runtipi_container(box, monkeypatch):
    from wam import app_rename, gateway_keys
    p = box.add("tg-style", BOTH)
    ran = []

    class Files:
        def __init__(self, root):
            assert root == box.root

        def _inner(self, path):
            return "/data/" + path.relative_to(box.root).as_posix()

    def denied(*a, **k):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", Files)
    monkeypatch.setattr(app_rename, "_sh", lambda script, *a: ran.append((script[:2], *a)) or
                        SimpleNamespace(returncode=0))
    monkeypatch.setattr(app_rename, "rt_write", lambda path, data, mode=None: ran.append(("write", path, data)))
    monkeypatch.setattr(ho.shutil, "copy2", denied)
    monkeypatch.setattr(ho.os, "chmod", denied)
    out = ho._rewrite(p, ho.without_hand_part(p, box.root, STORE, "tg-style")[0], "S")
    inner = "/data/user-config/wizardapps/tg-style/docker-compose.yml"
    assert ran[0] == ("cp", inner, inner + ".hand-S") and ran[1][:2] == ("write", inner) and b"runpy" not in ran[1][2]
    assert out["original"].endswith(".hand-S")


def test_an_app_manager_file_with_a_hand_command_stays_recognised(box):
    head = "# WAM private-provider internal bootstrap\n"
    p = box.add("tg-style", head + "services:\n  tg-style:\n    command: x\n    networks: !override [private]\n")
    assert box.run()[0]["retired"]
    after = p.read_text()
    assert after.startswith(head) and "command" not in after and "private" in after
    assert box.run() == [] and p.read_text() == after


@pytest.mark.parametrize("rows, trouble", [("0 running 0\n0 exited 0\n", None), ("3 running 0\n", "keeps restarting"),
                                           ("0 running 0\n0 exited 1\n", "exit code 1")])
def test_a_container_that_failed_beside_running_ones_counts(monkeypatch, rows, trouble):
    from wam import agent_link
    monkeypatch.setattr(agent_link, "_docker", lambda: ["docker"])
    monkeypatch.setattr(hr.subprocess, "run", lambda argv, **k: SimpleNamespace(stdout="a b" if "ps" in argv else rows))
    got = hr._container_trouble("x:wizardapps")
    assert got is None if trouble is None else trouble in got
