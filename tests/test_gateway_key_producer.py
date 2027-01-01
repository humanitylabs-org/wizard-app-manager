"""#387: the App Manager writes the gateway's grant keys (grants/agent-service.json) for every app with tools, behind
the off-by-default feature switch wizard/gateway-keys. Providers first, hand-written keys and rows adopted unchanged,
removal on uninstall, 0600 owned by the Agent Service's user."""
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wam import cli, gateway_keys  # noqa: E402

RUNTIPI_FILES = gateway_keys.RuntipiFiles

HAND = "ab" * 32
HOST = "host:agent-service"


class LocalFiles:
    """RuntipiFiles on the test's own disk: records each write (path, mode, uid, gid) instead of chowning."""

    def __init__(self, owners=None):
        self.writes = []
        self.owners = owners or {}

    def read(self, p):
        return Path(p).read_bytes() if Path(p).is_file() else None

    def stat(self, p):
        p = Path(p)
        if not p.exists() or p.is_symlink():
            return None
        st = p.stat()
        uid, gid = self.owners.get(str(p), (st.st_uid, st.st_gid))
        return stat.S_IMODE(st.st_mode), uid, gid

    def write(self, p, data, mode, uid, gid):
        p = Path(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.writes.append((p.name if p.name != "grants.json" else p.parent.parent.name, mode, uid, gid))
        tmp = p.with_name(p.name + ".t")
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        tmp.replace(p)
        self.owners[str(p)] = (uid, gid)


def test_runtipi_files_uses_the_app_manager_app_data_mount():
    """Runtipi mounts app-data at /app-data, separately from the rest of its root at /data."""
    files = RUNTIPI_FILES(Path("/srv/runtipi"))
    assert files._inner(Path("/srv/runtipi/app-data")) == "/app-data"
    assert files._inner(Path("/srv/runtipi/app-data/wizardapps/messenger/wizard/grants.json")) == (
        "/app-data/wizardapps/messenger/wizard/grants.json"
    )
    assert files._inner(Path("/srv/runtipi/media/example.txt")) == "/data/media/example.txt"


@pytest.fixture
def box(tmp_path):
    home = tmp_path / "wizard-os"
    home.mkdir()
    root = tmp_path / "runtipi"
    os_home = root / "app-data" / "wizardapps" / "wizard-agent-service" / "data" / "wizard-os"
    os_home.mkdir(parents=True)
    files = LocalFiles({str(os_home): (1000, 1000)})   # the service runs as uid 1000 here
    return SimpleNamespace(home=home, runtipi_root=root, os_home=os_home, files=files,
                           gw=os_home / "grants" / "agent-service.json")


def app(i, mcp=True, store="wizardapps"):
    return {"id": i, "urn": f"{i}:{store}", **({"mcp": {"url": "http://127.0.0.1:1/mcp"}} if mcp else {})}


def reg(*apps):
    return {"apps": [app("wizard-agent-service"), app("wizard-ux", mcp=False), *apps]}


def app_file(box, i, incoming=(), enforce=True):
    f = box.runtipi_root / "app-data" / "wizardapps" / i / "wizard" / "grants.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"outgoing": {}, "incoming": list(incoming), "enforce": enforce}))
    return f


def rows(f):
    return json.loads(f.read_text())["incoming"]


def gateway(box):
    return json.loads(box.gw.read_text())["outgoing"]


def test_mints_one_key_per_app_with_tools_and_publishes_rows_first(box):
    m, n = app_file(box, "messenger"), app_file(box, "notes")
    keys = iter(["11" * 32, "22" * 32])
    res = gateway_keys.sync(reg(app("messenger"), app("notes")), box.home, box.runtipi_root, files=box.files,
                            mint=lambda: next(keys))
    assert gateway(box) == {"messenger": "11" * 32, "notes": "22" * 32}
    assert rows(m) == [{"from": HOST, "sha256": gateway_keys.digest("11" * 32)}]
    assert rows(n) == [{"from": HOST, "sha256": gateway_keys.digest("22" * 32)}]
    # providers before the gateway file, which is 0600 and owned by the Agent Service's user
    assert [w[0] for w in box.files.writes] == ["messenger", "notes", "agent-service.json"]
    assert box.files.writes[-1][1:] == (0o600, 1000, 1000)
    assert res["minted"] == ["messenger", "notes"]
    assert "11" * 32 not in json.dumps(res)
    assert json.loads((box.home / gateway_keys.STATE).read_text()) == {"managed": ["messenger", "notes"]}


def test_the_doctor_row_passes_after_a_sync(box):
    app_file(box, "messenger")
    r = reg(app("messenger"))
    gateway_keys.sync(r, box.home, box.runtipi_root, files=box.files)
    name, ok, _ = gateway_keys.check(r, box.home, box.runtipi_root)
    assert name == gateway_keys.NAME and ok


def test_hand_written_key_and_row_are_adopted_unchanged(box):
    """Miguel's hand fix: key in the gateway file and its row in Messenger's file stay exactly as they are."""
    box.gw.parent.mkdir()
    box.gw.write_text(json.dumps({"outgoing": {"messenger": HAND}}))
    os.chmod(box.gw, 0o600)
    box.files.owners[str(box.gw)] = (1000, 1000)
    hand_row = {"from": HOST, "sha256": gateway_keys.digest(HAND)}
    m = app_file(box, "messenger", [{"from": "calendar", "sha256": "cc" * 32}, hand_row])
    before = m.read_bytes()
    res = gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files,
                            mint=lambda: pytest.fail("must not mint over a hand-written key"))
    assert gateway(box) == {"messenger": HAND}
    assert m.read_bytes() == before and box.files.writes == []   # nothing needed rewriting
    assert res["keys"] == ["messenger"] and res["minted"] == [] and res["rows_added"] == []


def test_a_hand_written_key_for_an_app_it_never_managed_is_kept(box):
    box.gw.parent.mkdir()
    box.gw.write_text(json.dumps({"outgoing": {"something-else": HAND}}))
    app_file(box, "messenger")
    gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    assert gateway(box)["something-else"] == HAND and "messenger" in gateway(box)


def test_uninstall_removes_the_row_then_the_key(box):
    m, n = app_file(box, "messenger", [{"from": "calendar", "sha256": "cc" * 32}]), app_file(box, "notes")
    gateway_keys.sync(reg(app("messenger"), app("notes")), box.home, box.runtipi_root, files=box.files)
    box.files.writes.clear()
    res = gateway_keys.sync(reg(app("notes")), box.home, box.runtipi_root, files=box.files)
    assert "messenger" not in gateway(box) and "notes" in gateway(box)
    assert rows(m) == [{"from": "calendar", "sha256": "cc" * 32}]   # the other app's row is untouched
    assert [w[0] for w in box.files.writes] == ["messenger", "agent-service.json"]
    assert res["removed"] == ["messenger"]
    assert json.loads((box.home / gateway_keys.STATE).read_text()) == {"managed": ["notes"]}


def test_app_folder_already_gone_still_drops_the_key(box):
    app_file(box, "messenger")
    gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    import shutil
    shutil.rmtree(box.runtipi_root / "app-data" / "wizardapps" / "messenger")
    gateway_keys.sync(reg(), box.home, box.runtipi_root, files=box.files)
    assert gateway(box) == {}


def test_other_stores_apps_without_tools_and_broken_files_are_left_alone(box):
    app_file(box, "messenger")
    bad = box.runtipi_root / "app-data" / "wizardapps" / "notes" / "wizard" / "grants.json"
    bad.parent.mkdir(parents=True)
    bad.write_text(json.dumps({"incoming": "nope"}))
    r = reg(app("messenger"), app("notes"), app("clock", mcp=False), app("mine", store="private-store"))
    res = gateway_keys.sync(r, box.home, box.runtipi_root, files=box.files)
    assert set(gateway(box)) == {"messenger"}
    assert json.loads(bad.read_text()) == {"incoming": "nope"}
    assert set(res["skipped"]) == {"notes", "mine"}


def test_no_grants_file_yet_means_no_key(box):
    gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    assert gateway(box) == {}


def test_nothing_happens_before_the_agent_service_made_its_data_folder(box, tmp_path):
    import shutil
    shutil.rmtree(box.os_home)
    app_file(box, "messenger")
    res = gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    assert box.files.writes == [] and "*" in res["skipped"]


def test_a_broken_gateway_file_is_never_replaced(box):
    box.gw.parent.mkdir()
    box.gw.write_text("{")
    app_file(box, "messenger")
    res = gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    assert box.gw.read_text() == "{" and box.files.writes == [] and "*" in res["skipped"]


def test_a_wrong_mode_gateway_file_is_fixed(box):
    app_file(box, "messenger")
    gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    os.chmod(box.gw, 0o644)
    box.files.writes.clear()
    gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files)
    assert box.files.writes == [("agent-service.json", 0o600, 1000, 1000)]


# ---------------------------------------------------------------- always on (bug lane, no switch)


def test_the_registry_hook_runs_the_producer_with_no_switch(box):
    """#387 ships as a bug fix: no feature switch; the hook always gives the gateway its keys."""
    app_file(box, "messenger")
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root)
    res = gateway_keys.sync_if_on(c, reg(app("messenger")), files=box.files)
    assert res["keys"] == ["messenger"] and "messenger" in gateway(box)


def test_the_pre_split_wizard_shell_gateway_gets_its_keys_too(tmp_path):
    """Codex on #632: a box still on the pre-split `wizard-shell` bundle uses the same file `path()` and the doctor
    check look at, so the producer must write it there instead of skipping the box."""
    home, root = tmp_path / "wizard-os", tmp_path / "runtipi"
    home.mkdir()
    os_home = root / "app-data" / "wizardapps" / "wizard-shell" / "data" / "wizard-os"
    os_home.mkdir(parents=True)
    files = LocalFiles({str(os_home): (1000, 1000)})
    box = SimpleNamespace(home=home, runtipi_root=root, files=files)
    app_file(box, "messenger")
    r = {"apps": [app("wizard-shell"), app("messenger")]}
    res = gateway_keys.sync(r, home, root, files=files)
    assert res["keys"] == ["messenger"]
    gw = os_home / "grants" / "agent-service.json"
    assert gateway_keys.path(home, root) == gw and "messenger" in json.loads(gw.read_text())["outgoing"]
    assert gateway_keys.check(r, home, root)[1] is True


def test_an_agent_service_on_the_host_gets_its_keys_in_the_wizard_home(tmp_path):
    """wizard-agent-service#987: a Service that runs on the host (no Runtipi Service app) reads its keys from the Wizard
    home. Its file held only a hand-written Messenger key, so Tinfoil refused every Look up call: the producer now keeps
    that file too, adopting the hand-written key and adding one for every other app with tools."""
    home, root = tmp_path / "wizard-os", tmp_path / "runtipi"
    (home / "grants").mkdir(parents=True)
    root.mkdir()
    gw = home / "grants" / "agent-service.json"
    gw.write_text(json.dumps({"outgoing": {"messenger": HAND}}))
    os.chmod(gw, 0o600)
    files = LocalFiles()
    box = SimpleNamespace(home=home, runtipi_root=root, files=files)
    app_file(box, "messenger", incoming=[{"from": HOST, "sha256": gateway_keys.digest(HAND)}])
    tinfoil = app_file(box, "wizard-tinfoil")
    r = {"apps": [app("wizard-ux", mcp=False), app("messenger"), app("wizard-tinfoil")]}
    res = gateway_keys.sync(r, home, root, files=files)
    assert res["keys"] == ["messenger", "wizard-tinfoil"] and res["minted"] == ["wizard-tinfoil"]
    keys = json.loads(gw.read_text())["outgoing"]
    assert keys["messenger"] == HAND
    assert rows(tinfoil) == [{"from": HOST, "sha256": gateway_keys.digest(keys["wizard-tinfoil"])}]
    assert stat.S_IMODE(gw.stat().st_mode) == 0o600
    # Without any of the Service's files in the Wizard home there is no Service here: nothing is written.
    bare, root2 = tmp_path / "bare", tmp_path / "runtipi2"
    bare.mkdir()
    root2.mkdir()
    out = gateway_keys.sync(r, bare, root2, files=LocalFiles())
    assert out["skipped"] == {"*": "no Agent Service from Wizard Apps installed"}
    assert not (bare / "grants").exists()


def test_the_host_service_file_is_written_on_the_host_and_app_rows_through_runtipi(tmp_path, monkeypatch):
    """With no injected files, the host Service's key file is a plain host file and each app's row goes through
    Runtipi (root-owned app-data)."""
    home, root = tmp_path / "wizard-os", tmp_path / "runtipi"
    (home / "app-tokens").mkdir(parents=True)
    root.mkdir()
    box = SimpleNamespace(home=home, runtipi_root=root)
    app_file(box, "wizard-tinfoil")
    seen = []
    local = LocalFiles()

    class Through(LocalFiles):
        def read(self, p):
            seen.append(("runtipi-read", Path(p).parent.parent.name))
            return local.read(p)

        def write(self, p, data, mode, uid, gid):
            seen.append(("runtipi-write", Path(p).parent.parent.name))
            return local.write(p, data, mode, uid, gid)

    monkeypatch.setattr(gateway_keys, "RuntipiFiles", lambda _root: Through())
    res = gateway_keys.sync({"apps": [app("wizard-tinfoil")]}, home, root)
    assert res["keys"] == ["wizard-tinfoil"]
    assert ("runtipi-write", "wizard-tinfoil") in seen
    assert all(name == "wizard-tinfoil" for _, name in seen)
    gw = home / "grants" / "agent-service.json"
    assert "wizard-tinfoil" in json.loads(gw.read_text())["outgoing"] and stat.S_IMODE(gw.stat().st_mode) == 0o600


def test_no_feature_switch_is_read(monkeypatch):
    import inspect
    from wam import feature_switches
    monkeypatch.setattr(feature_switches, "is_on", lambda *a, **k: (_ for _ in ()).throw(AssertionError("switch read")))
    src = inspect.getsource(gateway_keys)
    assert "feature_switches" not in src and "wizard/gateway-keys" not in src.replace("used to sit behind `wizard/gateway-keys`", "")


def test_a_failure_never_breaks_the_registry_write(box, monkeypatch):
    monkeypatch.setattr(gateway_keys, "sync", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("docker down")))
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root)
    assert gateway_keys.sync_if_on(c, reg()) == {"error": "docker down"}


def test_write_registry_calls_the_hook(monkeypatch):
    import inspect
    assert "gateway_keys.sync_if_on(c, reg)" in inspect.getsource(cli.write_registry)


def test_a_new_key_replaces_old_gateway_rows_but_keeps_other_callers(box):
    """Codex on #546: when the gateway gets a new key, an older host:agent-service row must stop working."""
    box.gw.parent.mkdir()
    box.gw.write_text(json.dumps({"outgoing": {"messenger": "not valid"}}))
    old = {"from": HOST, "sha256": gateway_keys.digest(HAND)}
    other = {"from": "calendar", "sha256": "cc" * 32}
    m = app_file(box, "messenger", [other, old])
    gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=box.files, mint=lambda: "33" * 32)
    assert gateway(box) == {"messenger": "33" * 32}
    assert rows(m) == [other, {"from": HOST, "sha256": gateway_keys.digest("33" * 32)}]


def test_concurrent_syncs_agree_on_one_key(box):
    """Codex on #546: registry writers overlap; two first-time syncs must not publish different keys."""
    import threading
    m = app_file(box, "messenger")
    errors = []

    def run():
        try:
            gateway_keys.sync(reg(app("messenger")), box.home, box.runtipi_root, files=LocalFiles(box.files.owners))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=run) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    assert rows(m) == [{"from": HOST, "sha256": gateway_keys.digest(gateway(box)["messenger"])}]


def test_doctor_leaves_other_stores_apps_to_their_store(box):
    """Codex on #546: an app from another store is not checked against app-data/wizardapps."""
    app_file(box, "messenger")
    r = reg(app("messenger"), app("mine", store="private-store"))
    gateway_keys.sync(r, box.home, box.runtipi_root, files=box.files)
    _, ok, detail = gateway_keys.check(r, box.home, box.runtipi_root)
    assert ok and detail.startswith("1 apps")


# ---- #1832: stock Runtipi opens the key file on every start and restart of the Agent Service

class OwnedFiles(LocalFiles):
    def own_dir(self, p, uid, gid):
        os.chmod(p, 0o700)
        self.owners[str(p)] = (uid, gid)


def opened(box):
    """The key file as stock Runtipi leaves it: a+rwx on the folder and the file."""
    box.gw.parent.mkdir()
    box.gw.write_text(json.dumps({"outgoing": {"messenger": HAND}, "owner_door": HAND}))
    os.chmod(box.gw, 0o777)
    os.chmod(box.gw.parent, 0o777)
    return OwnedFiles({str(box.gw): (1000, 1000)})


def modes(box):
    return stat.S_IMODE(box.gw.parent.stat().st_mode), stat.S_IMODE(box.gw.stat().st_mode)


def test_an_opened_key_file_is_private_again_with_the_same_content_and_owner(box):
    files = opened(box)
    before = box.gw.read_bytes()
    assert gateway_keys.keep_private(box.home, box.runtipi_root, files) is True
    assert modes(box) == (0o700, 0o600) and box.gw.read_bytes() == before
    assert files.writes == [("agent-service.json", 0o600, 1000, 1000)]
    # Private already: nothing is asked of the runtipi container (conftest's stand-in raises on any call).
    assert gateway_keys.keep_private(box.home, box.runtipi_root) is False


def test_keep_private_leaves_a_missing_or_linked_key_file_alone(box, tmp_path):
    assert gateway_keys.keep_private(box.home, box.runtipi_root) is False
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}")
    os.chmod(elsewhere, 0o644)
    box.gw.parent.mkdir()
    box.gw.symlink_to(elsewhere)
    assert gateway_keys.keep_private(box.home, box.runtipi_root) is False
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o644


class RestartingRuntipi:
    def app(self, urn):
        return {"app": {"status": "running"}}

    def restart(self, urn):
        pass

    start = stop = restart

    def wait_status(self, urn, want, timeout):
        return "running" if "running" in want else "stopped"


@pytest.mark.parametrize("verb,app_id,after", [
    ("restart", "wizard-agent-service:wizardapps", (0o700, 0o600)),
    ("start", "wizard-agent-service", (0o700, 0o600)),
    ("restart", "messenger", (0o777, 0o777)),
])
def test_an_agent_service_start_or_restart_ends_with_a_private_key_file(box, monkeypatch, verb, app_id, after):
    files = opened(box)
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", lambda root: files)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root, runtipi=RestartingRuntipi)
    assert cli.app_lifecycle(c, verb, app_id)["status"] == "running"
    assert modes(box) == after


def test_a_repair_that_fails_never_fails_the_restart(box, monkeypatch, capsys):
    opened(box)   # conftest's RuntipiFiles raises
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root, runtipi=RestartingRuntipi)
    assert "error" not in cli.app_lifecycle(c, "restart", "wizard-agent-service")
    assert "not private yet" in capsys.readouterr().err


def test_the_serve_watch_repairs_a_restart_wam_did_not_run(box, monkeypatch):
    from wam import stock_move
    files = opened(box)
    monkeypatch.setattr(gateway_keys, "RuntipiFiles", lambda root: files)
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root)
    stock_move._hands_off(box.home, "to-fork")                     # the way back from stock swaps folders: hands off
    assert gateway_keys.watch_step(c) == gateway_keys.WATCH_EVERY_S and modes(box) == (0o777, 0o777)
    stock_move._hands_off(box.home, "to-stock")                    # that move's last step restarts the Agent Service
    assert gateway_keys.watch_step(c) == gateway_keys.WATCH_EVERY_S and modes(box) == (0o700, 0o600)


def test_the_serve_watch_survives_a_failed_repair_and_waits_longer(box, capsys):
    opened(box)   # conftest's RuntipiFiles raises
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root)
    assert gateway_keys.watch_step(c) == gateway_keys.WATCH_RETRY_S
    assert "still open" in capsys.readouterr().err


def test_wam_serve_starts_the_watch():
    src = open(cli.__file__).read()
    serve = src[src.index('elif args.cmd == "serve":'):]
    assert "gateway_keys.start_watch(c)" in serve[:serve.index("srv.serve_forever()")]
