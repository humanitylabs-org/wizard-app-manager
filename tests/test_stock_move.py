"""Moving an existing box between the App Manager and stock Runtipi, and back (wizard-os#822, wam/stock_move.py)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from wam import stock_move as sm

FORK_OVR = """services:
  runtipi-reverse-proxy:
    ports: !override
    - 127.0.0.1:8480:80
    - 127.0.0.1:8443:443
  runtipi:
    image: ghcr.io/humanitylabs-org/wizard-app-manager@sha256:abc
    pull_policy: if_not_present
    environment:
      WIZARD_INDEX_URL: http://wizard-release-index:7789
  wizard-release-index:
    x-wizard-release-pins: true
    image: ghcr.io/humanitylabs-org/wizard-app-manager@sha256:abc
    entrypoint: [node, /release-index.mjs]
"""


class FakeBox:
    """Runtipi's database as a dict, root-owned file steps run as plain sh on a scratch Runtipi root."""

    def __init__(self, root: Path, apps: list[dict]):
        self.root = root
        self.apps = {a["id"]: dict(a) for a in apps}
        self.store_url = "https://apps.aiwizards.com"

    def psql(self, sql: str) -> str:
        if sql.startswith("SELECT url FROM app_store"):
            return self.store_url + "\n"
        if sql.startswith("SELECT"):
            return "".join(f"{a['id']}|{a['store']}|{a['version']}|{a['status']}\n" for a in self.apps.values())
        m = re.match(r"UPDATE app SET version=(\d+) WHERE app_name='([^']+)'", sql)
        if m:
            self.apps[m.group(2)]["version"] = int(m.group(1))
            return ""
        m = re.match(r"UPDATE app_store SET url='([^']+)'", sql)
        if m:
            self.store_url = m.group(1)
            return ""
        raise AssertionError(sql)

    def sh(self, script: str, *args: str, stdin: bytes | None = None) -> None:
        p = subprocess.run(["sh", "-c", script, "_", *args], input=stdin, capture_output=True)
        if p.returncode:
            raise RuntimeError(p.stderr.decode() or f"exit {p.returncode}")

    def data(self, rel: str) -> str:
        return str(self.root / rel.strip("/"))

    def put_tree(self, local, rel: str) -> None:
        if not (self.root / rel).exists():
            shutil.copytree(local, self.root / rel)


def _app(folder: Path, commit: str, tipi: int, compose: str, repo: str | None = None):
    folder.mkdir(parents=True)
    (folder / "config.json").write_text(json.dumps({"id": folder.name, "tipi_version": tipi}))
    (folder / ".wizard-commit").write_text(commit + "\n")
    (folder / "docker-compose.yml").write_text(compose)
    (folder / ".wizard-source").write_text(json.dumps({"repo": repo or f"humanitylabs-org/{folder.name}"}))


@pytest.fixture
def box(tmp_path, monkeypatch):
    root, home, store = tmp_path / "runtipi", tmp_path / "home", tmp_path / "store"
    (root / "user-config" / "wizardapps" / "files").mkdir(parents=True)
    (root / "user-config" / "tipi-compose.yml").write_text(FORK_OVR)
    (root / ".env").write_text("TIPI_VERSION=v4.12.0\n")
    home.mkdir()
    # What the App Manager installed: raw recipes (it compiles storage when it starts an app) and its index folder.
    _app(root / "apps" / "wizardapps" / "files", "c1", 4, "volumes: {data: {}}\n")
    _app(root / "apps" / "wizardapps" / "hermes-agent", "h1", 9, "fork hermes\n")
    _app(root / "apps" / "wizardapps" / "notes", "n1", 11, "fork notes\n")
    _app(root / "repos" / "wizardapps" / "apps" / "files", "c1", 4, "fork index copy\n")
    (root / "app-data" / "wizardapps" / "files" / "data").mkdir(parents=True)
    (root / "app-data" / "wizardapps" / "files" / "data" / "owner.txt").write_text("kept")
    # The generated stock store: compiled copies.
    (store / ".git").mkdir(parents=True)
    _app(store / "apps" / "files", "c1", 5, "stock files: ${APP_DATA_DIR}/volumes/data\n")
    _app(store / "apps" / "hermes-agent", "h1", 9, "stock hermes\n")
    _app(store / "apps" / "notes", "n2", 12, "stock notes\n")
    monkeypatch.setattr(sm, "clone_store", lambda url, dest: shutil.copytree(store, dest) and Path(dest))
    monkeypatch.setenv("WIZARD_OS_HOME", str(home))
    monkeypatch.delenv("WIZARD_STOCK_RUNTIPI", raising=False)
    fb = FakeBox(root, [{"id": "files", "store": "wizardapps", "version": 4, "status": "running"},
                        {"id": "hermes-agent", "store": "wizardapps", "version": 9, "status": "running"},
                        {"id": "notes", "store": "wizardapps", "version": 11, "status": "stopped"},
                        {"id": "nextcloud", "store": "migrated", "version": 3, "status": "running"}])
    return root, home, store, fb


URL = "https://github.com/humanitylabs-org/wizard-app-store/tree/stock"


def test_move_to_stock_and_back_keeps_every_app_and_its_data(box):
    root, home, _, fb = box
    st = sm.to_stock(root, home, fb, URL, stamp="S1")
    assert fb.store_url == URL
    assert sorted(st["apps"]) == ["files", "hermes-agent", "notes"]          # the other git store is left alone
    assert (root / "state" / "wizard-stock-move" / "S1" / "repo" / "apps" / "files").is_dir()
    assert (root / "state" / "wizard-stock-move" / "S1" / "apps" / "notes" / "docker-compose.yml").is_file()
    assert "stock hermes" in (root / "repos" / "wizardapps" / "apps" / "hermes-agent" / "docker-compose.yml").read_text()
    ovr = (root / "user-config" / "tipi-compose.yml").read_text()
    assert "wizard-app-manager" not in ovr and "wizard-release-index" not in ovr and "127.0.0.1:8480:80" in ovr
    assert "!override" in ovr

    restarted = []
    res = sm.finish(root, home, fb, restart=lambda ids: restarted.extend(ids) or {i: "recreated" for i in ids})
    assert res["failed"] == {} and sorted(res["moved"]) == ["files", "hermes-agent", "notes"]
    assert restarted == ["files", "hermes-agent"]                            # notes was stopped and stays stopped
    assert "stock files" in (root / "apps" / "wizardapps" / "files" / "docker-compose.yml").read_text()
    assert fb.apps["files"]["version"] == 5 and fb.apps["notes"]["version"] == 12
    assert (root / "app-data" / "wizardapps" / "files" / "data" / "owner.txt").read_text() == "kept"
    assert sm.finish(root, home, fb)["moved"] == []                          # a rerun does nothing more

    # On stock, wam wrote a share block into an override; the owner also updated notes there.
    (root / "user-config" / "wizardapps" / "files" / "docker-compose.yml").write_text(
        "services:\n  files:\n    volumes:\n    - {type: bind, source: /x, target: /claude}\n"
        "x-wizard-shares:\n  services:\n    files: [/claude]\n")
    fb.apps["notes"]["version"] = 13
    (home / "stock-runtipi.json").write_text('{"on": true}')

    back = sm.to_fork(root, home, fb)
    assert sorted(back["restored"]) == ["files", "hermes-agent"]
    assert "notes" in back["kept"]
    assert (root / "apps" / "wizardapps" / "files" / "docker-compose.yml").read_text() == "volumes: {data: {}}\n"
    assert fb.apps["files"]["version"] == 4 and fb.apps["notes"]["version"] == 13
    assert "x-wizard-shares" not in (root / "user-config" / "wizardapps" / "files" / "docker-compose.yml").read_text()
    assert back["unshared"] == ["files"] and "files" in back["restart"]
    assert not (home / "stock-runtipi.json").exists()
    assert "fork index copy" in (root / "repos" / "wizardapps" / "apps" / "files" / "docker-compose.yml").read_text()
    assert (root / "app-data" / "wizardapps" / "files" / "data" / "owner.txt").read_text() == "kept"

    got = []
    assert sm.settle(home, restart=lambda ids: got.extend(ids) or {})["failed"] == {}
    assert got == ["files", "hermes-agent"]
    assert sm.settle(home, restart=lambda ids: pytest.fail("settled twice"))["note"] == "nothing to settle"


def test_the_way_back_never_leaves_a_running_app_stopped(box):
    """wizard-os#822 (tester, 8 Dec): after a move back Messenger read stopped. The way back swaps app folders while
    stock Runtipi still runs, so the stock watchers are held off (busy) during the swap, and `settle` starts every app
    that ran before the move back and doesn't run now."""
    root, home, _, fb = box
    sm.to_stock(root, home, fb, URL, stamp="S1")
    sm.finish(root, home, fb, restart=lambda ids: {i: "recreated" for i in ids})
    (home / "stock-runtipi.json").write_text('{"on": true}')
    seen = []
    real_sh = fb.sh
    fb.sh = lambda *a: seen.append(sm.busy(home)) or real_sh(*a)
    back = sm.to_fork(root, home, fb)
    assert seen and all(seen) and not sm.busy(home)
    assert back["running"] == ["files", "hermes-agent"]                     # notes was stopped before the way back
    fb.apps["hermes-agent"]["status"] = "stopped"                            # something stopped it in between
    started = []
    res = sm.settle(home, restart=lambda ids: {"files": "recreated",
                                                "hermes-agent": "not running (stopped); applies on its next start"},
                    start=lambda ids: started.extend(ids) or {i: "started" for i in ids})
    assert started == ["hermes-agent"] and res["failed"] == {}
    assert res["restarted"]["hermes-agent"] == "started"


def test_a_way_back_start_that_fails_is_tried_again(box):
    root, home, _, fb = box
    sm.to_stock(root, home, fb, URL, stamp="S1")
    sm.finish(root, home, fb, restart=lambda ids: {i: "recreated" for i in ids})
    sm.to_fork(root, home, fb)
    res = sm.settle(home, restart=lambda ids: {i: "not running (stopped)" for i in ids},
                    start=lambda ids: {i: ("error: boom" if i == "files" else "running") for i in ids})
    assert res["failed"] == {"files": "error: boom"}
    again = []
    sm.settle(home, restart=lambda ids: {}, start=lambda ids: again.extend(ids) or {i: "started" for i in ids})
    assert "files" in again and sm.read_state(home)["phase"] == "done"


def test_an_app_missing_from_the_stock_store_keeps_the_box_as_it_is(box):
    root, home, store, fb = box
    shutil.rmtree(store / "apps" / "notes")
    before = (root / "user-config" / "tipi-compose.yml").read_text()
    with pytest.raises(sm.MoveRefused, match="not in the stock Wizard store: notes"):
        sm.to_stock(root, home, fb, URL, stamp="S2")
    assert (root / "user-config" / "tipi-compose.yml").read_text() == before
    assert fb.store_url == "https://apps.aiwizards.com"
    assert not list(home.glob("stock-move-store-*"))
    assert not (home / sm.STATE).exists()


def test_the_move_never_moves_the_hermes_engine(box):
    root, home, store, fb = box
    (store / "apps" / "hermes-agent" / ".wizard-commit").write_text("h2\n")
    with pytest.raises(sm.MoveRefused, match="Hermes engine"):
        sm.to_stock(root, home, fb, URL, stamp="S3")
    assert fb.store_url == "https://apps.aiwizards.com"


def test_an_engine_the_release_still_updates_asks_the_installer_to_come_back(box, monkeypatch, tmp_path):
    """#1918: the ordinary update step moves the engine to the release's approved pin, the move itself never does."""
    root, home, store, fb = box
    (store / "apps" / "hermes-agent" / ".wizard-commit").write_text("h2\n")
    pins = tmp_path / "pins.json"
    monkeypatch.setenv("WIZARD_RELEASE_PINS", str(pins))

    def refused(commit, approved=True):
        pins.write_text(json.dumps({"default_apps": {"agent": {"commit": commit}}}))
        monkeypatch.setattr("wam.release_pins.load", lambda: json.loads(pins.read_text()))
        monkeypatch.setattr("wam.hermes_promotion.promotion", lambda doc: "p1" if approved else None)
        with pytest.raises(sm.MoveRefused, match="Hermes engine") as e:
            sm.check(root, home, fb, URL, "S3")
        return e.type
    assert refused("h2") is sm.MoveLater
    assert refused("h3") is sm.MoveRefused                      # the release pins another engine than the store
    assert refused("h2", approved=False) is sm.MoveRefused      # not approved: James's call
    shutil.rmtree(store / "apps" / "notes")
    assert refused("h2") is sm.MoveRefused                      # an app is missing too: no point in coming back
    assert not list(home.glob("stock-move-store-*"))


def test_only_a_4_12_runtipi_base_moves(box):
    root, home, _, fb = box
    (root / ".env").write_text("TIPI_VERSION=v4.10.2\n")
    with pytest.raises(sm.MoveRefused, match="v4.10.2"):
        sm.to_stock(root, home, fb, URL, stamp="S4")
    # The installer checks first and then brings the base to 4.12 (wam/runtipi_base.py, #1918).
    p, clone = sm.check(root, home, fb, URL, "S4", base="v4.12.0")
    assert p["ok"] and clone.is_dir()


def test_a_box_installed_stock_goes_back_without_a_saved_copy(box):
    root, home, _, fb = box
    (home / "stock-runtipi.json").write_text('{"on": true}')
    back = sm.to_fork(root, home, fb)
    assert back["restored"] == [] and not (home / "stock-runtipi.json").exists()
    assert (root / "apps" / "wizardapps" / "notes" / "docker-compose.yml").read_text() == "fork notes\n"


def test_store_url_reads_like_runtipi():
    assert sm.split_store_url(URL) == ("https://github.com/humanitylabs-org/wizard-app-store", "stock")
    assert sm.split_store_url("https://github.com/o/r") == ("https://github.com/o/r", None)


def test_a_failed_restart_keeps_the_step_retryable(box):
    root, home, _, fb = box
    sm.to_stock(root, home, fb, URL, stamp="S5")
    res = sm.finish(root, home, fb, restart=lambda ids: {i: "error: busy" if i == "files" else "recreated" for i in ids})
    assert res["failed"] == {"files": "error: busy"}
    again = sm.finish(root, home, fb, restart=lambda ids: {i: "recreated" for i in ids})
    assert again["failed"] == {} and sm.read_state(home)["phase"] == "done"
    sm.to_fork(root, home, fb)
    assert sm.settle(home, restart=lambda ids: {i: "error: down" for i in ids})["failed"]
    got = []
    assert sm.settle(home, restart=lambda ids: got.extend(ids) or {i: "recreated" for i in ids})["failed"] == {}
    assert got == ["files", "hermes-agent", "notes"] and sm.read_state(home)["phase"] == "done"


def test_a_move_that_fails_half_way_puts_the_app_manager_back(box, monkeypatch):
    root, home, _, fb = box
    ovr = (root / "user-config" / "tipi-compose.yml").read_text()
    real = sm.strip_manager

    def broken(p, stamp=None):
        real(p, stamp)                                   # the override is already rewritten when it fails
        raise OSError("disk full")
    monkeypatch.setattr(sm, "strip_manager", broken)
    with pytest.raises(OSError):
        sm.to_stock(root, home, fb, URL, stamp="S6")
    assert sm.read_state(home)["phase"] == "undone"
    assert fb.store_url == "https://apps.aiwizards.com"
    assert (root / "user-config" / "tipi-compose.yml").read_text() == ovr
    assert "fork index copy" in (root / "repos" / "wizardapps" / "apps" / "files" / "docker-compose.yml").read_text()
    assert not list(home.glob("stock-move-store-*"))
    monkeypatch.setattr(sm, "strip_manager", real)
    assert sm.to_stock(root, home, fb, URL, stamp="S7")["phase"] == "swapped"    # a new try starts over


def test_a_killed_move_is_undone_by_the_next_run_without_the_switch(box, monkeypatch):
    root, home, _, fb = box
    monkeypatch.setattr(sm, "strip_manager", lambda p, stamp=None: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(sm, "undo", lambda *a: (_ for _ in ()).throw(RuntimeError("killed")))
    with pytest.raises(KeyboardInterrupt):
        sm.to_stock(root, home, fb, URL, stamp="S8")
    monkeypatch.undo()
    st = sm.read_state(home)
    assert st["phase"] == "swapping" and fb.store_url == URL
    assert (root / "repos" / "wizardapps" / ".git").is_dir()
    assert sm.undo(root, home, fb) == {"undone": True}
    assert fb.store_url == "https://apps.aiwizards.com"
    assert not (root / "repos" / "wizardapps" / ".git").exists()
    assert "fork index copy" in (root / "repos" / "wizardapps" / "apps" / "files" / "docker-compose.yml").read_text()
    assert sm.undo(root, home, fb) == {"undone": False}


def test_an_unreadable_hermes_commit_refuses_the_move(box):
    root, home, _, fb = box
    (root / "apps" / "wizardapps" / "hermes-agent" / ".wizard-commit").unlink()
    with pytest.raises(sm.MoveRefused, match="can't be read"):
        sm.to_stock(root, home, fb, URL, stamp="S9")


def test_a_store_hermes_without_a_commit_refuses_the_move(box):
    root, home, store, fb = box
    (store / "apps" / "hermes-agent" / ".wizard-commit").unlink()
    with pytest.raises(sm.MoveRefused, match="names no commit"):
        sm.to_stock(root, home, fb, URL, stamp="S10")
    assert fb.store_url == "https://apps.aiwizards.com"


def test_a_swap_whose_stock_start_failed_is_undone_without_the_switch(box):
    root, home, _, fb = box
    ovr = (root / "user-config" / "tipi-compose.yml").read_text()
    assert sm.to_stock(root, home, fb, URL, stamp="S11")["phase"] == "swapped"
    # Runtipi's own image never started, so stock-runtipi.json was never written: the next run has no switch.
    assert sm.undo(root, home, fb) == {"undone": True}
    assert fb.store_url == "https://apps.aiwizards.com"
    assert (root / "user-config" / "tipi-compose.yml").read_text() == ovr
    assert not (root / "repos" / "wizardapps" / ".git").exists()
    assert "fork index copy" in (root / "repos" / "wizardapps" / "apps" / "files" / "docker-compose.yml").read_text()
    assert (root / "apps" / "wizardapps" / "notes" / "docker-compose.yml").read_text() == "fork notes\n"


def test_a_way_back_that_stops_half_way_keeps_the_switch_on_and_runs_again(box, monkeypatch):
    root, home, _, fb = box
    sm.to_stock(root, home, fb, URL, stamp="S12")
    sm.finish(root, home, fb, restart=lambda ids: {i: "recreated" for i in ids})
    (home / "stock-runtipi.json").write_text('{"on": true}')
    real = sm.write_state
    monkeypatch.setattr(sm, "write_state", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        sm.to_fork(root, home, fb)
    assert (home / "stock-runtipi.json").exists()        # still a stock box: the next =0 run moves it back
    monkeypatch.setattr(sm, "write_state", real)
    back = sm.to_fork(root, home, fb)
    assert not (home / "stock-runtipi.json").exists() and back["phase"] == "swapped"
    assert (root / "apps" / "wizardapps" / "notes" / "docker-compose.yml").read_text() == "fork notes\n"
    assert "fork index copy" in (root / "repos" / "wizardapps" / "apps" / "files" / "docker-compose.yml").read_text()


@pytest.mark.parametrize("state,stock,want", [
    ('{"direction": "to-stock", "phase": "swapping"}', "0", "undo"),
    ('{"direction": "to-stock", "phase": "swapped"}', "0", "undo"),
    ('{"direction": "to-stock", "phase": "swapped"}', "1", "resume"),
    ('{"direction": "to-stock", "phase": "finishing"}', "1", "resume"),
    ('{"direction": "to-fork", "phase": "swapped"}', "0", "resume"),
    ('{"direction": "to-stock", "phase": "done"}', "0", ""),
])
def test_the_installer_resumes_or_undoes_a_half_move(tmp_path, state, stock, want):
    src = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
    start = src.index('MOVE_AT="$(')
    block = src[start:src.index("\nfi\n", start) + 4]
    (tmp_path / ".wizard-os").mkdir()
    (tmp_path / ".wizard-os" / "stock-move.json").write_text(state)
    out = subprocess.run(["bash", "-c", f'MOVE=""; STOCK={stock}\n{block}\necho "[$MOVE]"'],
                         env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert out.stdout.strip() == f"[{want}]", out.stderr
