"""#1839: switching an alongside box to standard mode left the Agent Service on data it doesn't own (rootless Docker),
created no main agent, and said it had succeeded."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import alongside, alongside_off, claude_login, cli
from wam.backup import dockercli

AS, UX, CLAUDE, STORE = "wizard-agent-service", "wizard-ux", "wizard-claude", cli.STORE
IMAGE = "ghcr.io/humanitylabs-org/wizard-agent-service@sha256:" + "3" * 64


class RT:
    def __init__(self, ids):
        self.apps = {i: {"status": "running", "config": {}} for i in ids}
        self.reqs = []

    def app(self, urn):
        a = self.apps.get(urn.split(":")[0])
        return {"app": a} if a else {}

    def wait_status(self, urn, wanted, timeout):
        a = self.apps[urn.split(":")[0]]
        if a["status"] == "restarting":   # settles while the caller waits
            a["status"] = "running"
        return a["status"]

    def req(self, method, path, body=None, timeout=None):
        self.reqs.append((method, path, body))


@pytest.fixture
def box(tmp_path, monkeypatch):
    """An alongside box on rootless Docker. `log` holds each stop, start and helper container in order."""
    home, root = tmp_path / "wos", tmp_path / "runtipi"
    home.mkdir()
    log, rt = [], RT([AS, UX])
    b = SimpleNamespace(c=SimpleNamespace(home=home, runtipi_root=root, runtipi=lambda: rt), rt=rt, log=log, home=home,
                        root=root, rootless=True, chown_rc=0)
    for app in (AS, UX):
        for d in ("apps", "user-config"):
            (root / d / STORE / app).mkdir(parents=True)
        (root / "apps" / STORE / app / "docker-compose.yml").write_text(
            f"services:\n  {app}:\n    image: {IMAGE}\n    user: 1000:1000\n")
        (root / "user-config" / STORE / app / "docker-compose.yml").write_text(
            f"services:\n  {app}:\n    user: '0:1000'\n")
    (root / "app-data" / STORE / AS / "data" / "state").mkdir(parents=True)
    (root / "media" / "Inbox").mkdir(parents=True)
    alongside.save(home, {"mode": "alongside", "shell": {}, "agent": {
        "id": "host-hermes", "name": "host Hermes", "origin": "http://127.0.0.1:8642",
        "hermes_home": str(tmp_path / ".hermes"), "uid": 1234, "gid": 1234}})
    (home / "release.json").write_text(json.dumps({"release": "0.3.1", "mode": "alongside", "status": "pinned"}))
    monkeypatch.setattr(alongside, "docker_rootless", lambda: b.rootless)
    monkeypatch.setattr(alongside, "local_image", lambda argv, images: images[0])
    monkeypatch.setattr(dockercli, "docker", lambda *a, **k: ["docker"])

    def helper(argv, what):
        log.append(("give", argv))
        if b.chown_rc:
            raise SystemExit(f"{what}: no space left on device")
    monkeypatch.setattr(alongside, "_helper_run", helper)
    monkeypatch.setattr(cli, "installed_ids", lambda r: set(rt.apps))
    monkeypatch.setattr(cli, "_app_container_states", lambda urn: [])

    def lifecycle(c, verb, app, timeout=300):
        log.append((verb, app))
        rt.apps[app]["status"] = "stopped" if verb == "stop" else "running"
        return {"status": rt.apps[app]["status"]}
    monkeypatch.setattr(cli, "app_lifecycle", lifecycle)
    return b


def off(b):
    return cli.alongside_cmd(b.c, False, True, None, None)


def verbs(b):
    return [(x[0], x[1]) if x[0] != "give" else "give" for x in b.log]


def record(b):
    return alongside_off.load(b.home)


def test_rootless_state_goes_back_to_the_recipe_user_between_stop_and_start(box):
    out = off(box)
    assert verbs(box) == [("stop", AS), "give", "give", ("start", AS), ("stop", UX), ("start", UX)]
    data, media = [x[1] for x in box.log if x[0] == "give"]
    assert f"{box.root}/app-data/{STORE}/{AS}/data:/give/0" in data
    assert f"{box.root}/media/Inbox:/give/0" in media
    for argv in (data, media):   # only what the alongside identity owns: an extra agent's own files stay its own
        assert argv[-1] == "find /give -mindepth 1 -user 0 -exec chown -h 1000:1000 {} +"
        assert argv[argv.index("--user") + 1] == "0:0" and IMAGE in argv
    assert out["restarted"] == [AS, UX] and "errors" not in out
    assert out["next"] == "wam bootstrap"
    receipt = json.loads((box.home / "release.json").read_text())
    assert receipt == {"release": "0.3.1", "mode": "fresh", "status": "pinned"}
    assert alongside.load(box.home) is None and record(box) == {"apps": {}, "media": None, "agent_key": True}


def test_rootful_hands_back_from_the_owners_own_uid_and_skips_uid_1000(box):
    box.rootless = False
    off(box)
    assert box.log[1][1][-1] == "find /give -mindepth 1 -user 1234 -exec chown -h 1000:1000 {} +"
    st = {**json.loads('{"mode": "alongside", "shell": {}}'), "agent": {"uid": 1000, "gid": 1000}}
    alongside.save(box.home, st)
    box.log.clear()
    off(box)
    assert "give" not in verbs(box) and ("start", AS) in verbs(box)   # the owner IS the recipe's user


def test_a_claude_app_run_as_the_owner_is_handed_back_too(box):
    box.rt.apps[CLAUDE] = {"status": "running"}
    d = box.root / "apps" / STORE / CLAUDE
    d.mkdir(parents=True)
    (d / "docker-compose.yml").write_text(
        f"services:\n  wizard-claude-engine:\n    image: {IMAGE}\n    user: '1000'\n    volumes: ['x:/claude']\n")
    ovr = box.root / "user-config" / STORE / CLAUDE / "docker-compose.yml"
    ovr.parent.mkdir()
    claude_login.apply(ovr, ["wizard-claude-engine"], box.root, "0:0")
    (box.root / "app-data" / STORE / CLAUDE / "data").mkdir(parents=True)
    out = off(box)
    assert CLAUDE in out["restarted"]
    give = next(x[1] for x in box.log if x[0] == "give" and any(f"/{CLAUDE}/data:" in a for a in x[1]))
    assert give[-1].endswith("-user 0 -exec chown -h 1000:1000 {} +")


def test_a_failed_hand_over_is_reported_kept_and_finished_by_the_next_bootstrap(box, capsys):
    box.chown_rc = 1
    out = off(box)
    assert "no space left" in out["errors"][AS] and ("start", AS) not in verbs(box)   # never started on foreign files
    assert out["next"] == f"wam app update {AS} && wam bootstrap" and "not switched" in capsys.readouterr().err
    assert record(box)["apps"][AS]["up"] is True
    box.chown_rc, box.log[:] = 0, []
    assert cli.finish_alongside_off(box.c)["restarted"] == [AS]   # the first run stopped it, this one starts it
    assert verbs(box) == [("stop", AS), "give", "give", ("start", AS)] and record(box)["apps"] == {}


def test_off_says_failed_in_its_exit_code(box, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Config", lambda: box.c)
    box.chown_rc = 1
    assert cli.main(["alongside", "--off"]) == 1
    capsys.readouterr()


def test_without_the_app_manager_the_switch_waits_for_the_next_update(box):
    def down():
        raise cli.RuntipiError("connection refused")
    box.c.runtipi, up = down, box.c.runtipi
    out = off(box)
    assert box.log == [] and "app-manager" in out["errors"]
    assert out["next"] == f"wam app update {AS} && wam app update {UX} && wam bootstrap"
    box.c.runtipi = up
    assert cli.finish_alongside_off(box.c, only={AS})["restarted"] == [AS]
    assert list(record(box)["apps"]) == [UX]


def test_an_app_the_owner_stopped_is_handed_over_but_stays_stopped(box):
    box.rt.apps[AS]["status"] = "stopped"
    off(box)
    assert verbs(box)[:2] == ["give", "give"] and ("start", AS) not in verbs(box)


def test_an_app_the_network_watch_is_restarting_counts_as_running(box):
    box.rt.apps[UX]["status"] = "restarting"
    assert off(box)["restarted"] == [AS, UX]


def test_a_crash_looping_service_counts_as_running(box, monkeypatch):
    box.rt.apps[AS]["status"] = "stopped"
    monkeypatch.setattr(cli, "_app_container_states", lambda urn: ["restarting"] if AS in urn else [])
    off(box)
    assert ("start", AS) in verbs(box)


def test_a_box_an_older_app_manager_switched_off_is_repaired(box, monkeypatch):
    alongside.disable(box.home)   # the old --off: no record, the state still belongs to the owner
    assert cli.finish_alongside_off(box.c)["restarted"] == [AS]
    assert "give" in verbs(box) and record(box)["agent_key"] is True
    box.log.clear()
    alongside_off._path(box.home).unlink()
    mine = os.getuid()
    monkeypatch.setattr(alongside_off.os, "getuid", lambda: mine + 1)   # a standard box: the service's own subuid
    assert cli.finish_alongside_off(box.c) is None and box.log == []


def test_turning_alongside_on_again_drops_the_unfinished_switch(box, monkeypatch):
    box.chown_rc = 1
    off(box)
    monkeypatch.setattr(alongside, "detect", lambda home: {"found": True, "api_origin": "http://127.0.0.1:8642"})
    alongside.enable(box.home, box.home)
    assert not (box.home / alongside_off.FILE).exists()
    assert cli.finish_alongside_off(box.c) is None


def test_the_agent_service_gets_the_container_agents_key(box, monkeypatch):
    off(box)
    monkeypatch.setattr(cli, "_alongside_apps", lambda c, rt=None: {AS: "service", UX: "shell"})
    box.log.clear()
    assert cli.share_agent_key(box.c, box.rt) is False and record(box)["agent_key"]   # no agent yet: asked again later
    env = box.root / "app-data" / STORE / "hermes-agent" / "app.env"
    env.parent.mkdir(parents=True)
    env.write_text("HERMES_API_KEY=container-key\n")
    box.rt.apps["hermes-agent"] = {"status": "running"}
    box.rt.apps[AS]["config"] = {"port": 8797, "WIZARD_HERMES_API_KEY": "host-key"}
    works = cli.app_lifecycle
    monkeypatch.setattr(cli, "app_lifecycle", lambda *a, **k: {"error": "restart did not finish"})
    with pytest.raises(RuntimeError, match="did not finish"):
        cli.share_agent_key(box.c, box.rt)
    monkeypatch.setattr(cli, "app_lifecycle", works)
    box.rt.apps[AS]["config"] = {**box.rt.apps[AS]["config"], "WIZARD_HERMES_API_KEY": "container-key"}   # saved by it
    assert cli.share_agent_key(box.c, box.rt) is True   # the next run still restarts the service on the new key
    assert box.rt.reqs == [("PATCH", f"/app-lifecycle/{AS}:{STORE}/update-config",
                            {"port": 8797, "WIZARD_HERMES_API_KEY": "container-key"})]
    assert box.log == [("restart", AS)] and not (box.home / alongside_off.FILE).exists()
    assert cli.share_agent_key(box.c, box.rt) is False   # once: an owner's later key is his


@pytest.mark.parametrize("failed, code", [({}, 0), ({"files": "image pull denied"}, 1)])
def test_bootstrap_exits_non_zero_when_an_app_failed(monkeypatch, capsys, failed, code):
    monkeypatch.setattr(cli, "bootstrap", lambda c: {"installed": [], "failed": failed})
    assert (cli.main(["bootstrap"]) or 0) == code
    assert json.loads(capsys.readouterr().out)["failed"] == failed


def test_the_hand_over_command_changes_only_the_named_owner(tmp_path):
    """The real find | chown, on files this user owns: chown to oneself is allowed without root."""
    (tmp_path / "a b").mkdir()
    (tmp_path / "a b" / "x").write_text("1")
    (tmp_path / "link").symlink_to("/etc/passwd")
    me = f"{os.getuid()}:{os.getgid()}"

    def run(uid):
        return subprocess.run(["sh", "-c", f"find {tmp_path} -mindepth 1 -user {uid} -exec chown -h {me} {{}} +"],
                              capture_output=True, text=True)
    assert run(os.getuid()).returncode == 0 and run(4242).stderr == ""


def test_activate_refuses_while_the_original_host_gateway_runs_on_this_box(tmp_path):
    from wam.backup import capture, restore
    hermes, home = tmp_path / ".hermes", tmp_path / ".wizard-os"
    hermes.mkdir()
    home.mkdir()
    (hermes / "config.yaml").write_text("{}")
    b = SimpleNamespace(home=home, env={"HOME": str(tmp_path)}, mode=lambda: "full")
    manifest = {"name": capture.box_name(b), "source": {"mode": "alongside", "paths": {"wizard_home": str(home)}}}
    gateway = subprocess.Popen([sys.executable, "-c", "import time; print(flush=True); time.sleep(60)",
                                "hermes", "gateway", "run"], stdout=subprocess.PIPE)
    gateway.stdout.readline()   # it runs: right after the exec its command line can still read as empty
    try:
        (hermes / "gateway.pid").write_text(json.dumps({"pid": gateway.pid}))
        assert restore._original_gateway(b, manifest) == str(hermes)
        assert restore._original_gateway(b, {**manifest, "name": "another-box"}) is None
        assert restore._original_gateway(b, {**manifest, "source": {**manifest["source"], "mode": "full"}}) is None
        j = {"status": "restored", "stamp": "s", "manifest": manifest}
        b.installed = dict
        with pytest.MonkeyPatch.context() as m, pytest.raises(restore.RestoreError, match="hermes gateway uninstall"):
            m.setattr(restore, "last_restore", lambda box: (tmp_path, j))
            restore.activate.__wrapped__(b, True)
    finally:
        gateway.kill()
        gateway.communicate()
    assert restore._original_gateway(b, manifest) is None   # stopped: the pid file alone doesn't block


def test_a_moved_box_reads_as_fresh_to_the_installer(box):
    """get.sh's own wos_mode on the files --off leaves (a re-run went back to alongside)."""
    get_sh = (Path(__file__).parents[1] / "get.sh").read_text()
    fn = get_sh[get_sh.index("wos_mode() {"):get_sh.index("# A fresh WizardOS already on this box")]
    user = box.home.parent / "user"
    user.mkdir()
    (box.home / "apps.json").write_text("{}")
    (user / ".wizard-os").symlink_to(box.home)
    script = f"home_of() {{ echo {user}; }}\n{fn}\nwos_mode x"

    def ask():
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout.strip()
    assert ask() == "alongside"
    off(box)
    assert ask() == "fresh"


def _restore_box(box, mode, uid):
    from wam.backup import restore
    runner = SimpleNamespace(container_owner=lambda u, g: (uid, 1000))
    r = SimpleNamespace(steps=[], step=lambda **kw: r.steps.append(kw))
    b = SimpleNamespace(home=box.home, runtipi_root=box.root, runner=runner, mode=lambda: mode)
    apps = [{"id": AS, "urn": f"{AS}:{STORE}", "provides": ["agent-service"]},
            {"id": UX, "urn": f"{UX}:{STORE}", "provides": ["shell"]}]
    return lambda source: restore._standard_owners(b, r, {"source": {"mode": source}}, apps), r


def test_a_backup_made_alongside_is_handed_to_the_recipe_user_on_a_standard_box(box):
    put_back, r = _restore_box(box, "full", 0)
    put_back("alongside")   # the archive keeps the source's owners: the service ran as uid 0 there
    assert [x[1][-1] for x in box.log] == ["find /give -mindepth 1 -user 0 -exec chown -h 1000:1000 {} +"]
    assert r.steps == [{"kind": "app_owner", "urn": f"{AS}:{STORE}"}]


@pytest.mark.parametrize("here, source, uid", [("alongside", "alongside", 0), ("full", "full", 0),
                                               ("full", "alongside", 1000)])
def test_any_other_restore_leaves_owners_alone(box, here, source, uid):
    put_back, _ = _restore_box(box, here, uid)
    put_back(source)
    assert box.log == []


@pytest.mark.parametrize("mode, uid, gives", [("full", 0, True), ("full", 1001, True), ("full", 1000, False),
                                              ("alongside", 0, False)])
def test_restored_files_belong_to_the_apps_on_a_standard_box(box, tmp_path, mode, uid, gives):
    """After an import on rootless Docker no app could save into Documents or Inbox any more."""
    from wam.backup import restore
    stage = tmp_path / "stage"
    stage.mkdir()
    b = SimpleNamespace(mode=lambda: mode, appdata=SimpleNamespace(image=lambda: "ghcr.io/x/runtipi:1"),
                        runner=SimpleNamespace(container_owner=lambda u, g: (uid, 1000)))
    assert restore._files_owner(b, stage) is None
    assert [x[1][-1] for x in box.log] == (
        [f"find /give -mindepth 1 -user {uid} -exec chown -h 1000:1000 {{}} +"] if gives else [])


def test_an_import_never_brings_or_replaces_this_boxs_runtipi_key():
    """`wam serve` writes it again within a minute: set aside, it stopped the import with "refusing to overwrite"."""
    from wam.backup.box import skip_home_entry
    assert skip_home_entry("runtipi-cli-key", False) and skip_home_entry(alongside_off.FILE, False)


def test_the_backup_file_helper_speaks_host_ids_on_rootless_docker(tmp_path):
    """The import failed on `fchown ... invalid argument`: a host uid was handed to a container that can't map it."""
    from wam.backup import filesystem
    rows = [(0, 1000, 1), (1, 100000, 65536)]
    b = SimpleNamespace(home=tmp_path, runtipi_root=tmp_path / "rt", files_root=lambda: tmp_path / "media",
                        runner=SimpleNamespace(rootless=lambda: True, id_map=lambda kind: rows))
    sent, answer = [], [0o100600, 1, 1, 1, 1000, 0, 5, 1, 1, 1]
    access = filesystem.Access(b)
    access.proc = SimpleNamespace(stdin=SimpleNamespace(write=lambda t: sent.append(json.loads(t)), flush=lambda: None),
                                  stdout=SimpleNamespace(readline=lambda: json.dumps({"ok": True, "value": answer})))
    access.call("chown", tmp_path / ".env", uid=100999, gid=1000)
    assert (sent[0]["uid"], sent[0]["gid"]) == (1000, 0)
    st = access.call("stat", tmp_path / ".env")
    assert (st[4], st[5]) == (100999, 1000)
    with pytest.raises(OSError, match="outside the Docker user namespace"):
        access.call("chown", tmp_path / ".env", uid=500, gid=1000)
    b.runner.rootless = lambda: False
    plain = filesystem.Access(b)
    plain.proc = access.proc
    plain.call("chown", tmp_path / ".env", uid=100999, gid=1000)
    assert (sent[-1]["uid"], sent[-1]["gid"]) == (100999, 1000)
