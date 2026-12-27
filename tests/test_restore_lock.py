"""A backup import or undo and what starts apps by itself never overlap (#1846)."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from wam import app_updates, cli, connections, gateway_keys, network, restore_lock
from wam.backup import restore
from test_backup_flow import _cli, _export, isolated, world  # noqa: F401 (fixtures)

KEPT = "mine:wizardapps"      # an app of the new box that the backup does not hold


def _free(root) -> bool:
    with restore_lock.no_restore(root, wait=False) as free:
        return free


def _import(world):
    out, _ = _export(world)
    code, rep = _cli(world["new"].box(), "import", str(out), "--key-file", str(world["keyfile"]), "--yes")
    assert code == 0, rep
    return rep


def test_lock_creates_nothing_and_ends_with_the_process(tmp_path):
    code = ("import sys, time\nfrom wam import restore_lock\n"
            "with restore_lock.replacing(sys.argv[1]):\n    print('held', flush=True)\n    time.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE, text=True,
                         cwd=Path(__file__).parents[1])
    assert p.stdout.readline() == "held\n"
    assert not _free(tmp_path)
    p.kill()
    p.wait()
    assert _free(tmp_path)
    assert not list(tmp_path.iterdir())


def test_a_box_without_the_folder_is_never_held_back(tmp_path):
    assert _free(tmp_path / "missing")


def test_restore_waits_for_a_step_already_going_then_refuses(tmp_path):
    said = []
    with restore_lock.no_restore(tmp_path):
        with pytest.raises(restore_lock.RestoreBusy, match="nothing was changed"):
            with restore_lock.replacing(tmp_path, timeout=0.05, log=said.append, sleep=lambda s: time.sleep(0.01)):
                pass
    assert len(said) == 1
    with restore_lock.replacing(tmp_path) as hold:
        assert not _free(tmp_path)
        hold.release()
        assert _free(tmp_path)


def test_network_watch_waits_for_the_restore(tmp_path, monkeypatch):
    monkeypatch.delenv("WAM_NETWORK_WATCH", raising=False)
    steps, ran = [], threading.Event()
    monkeypatch.setattr(network, "watch", lambda step: steps.append(step))
    monkeypatch.setattr(cli, "network_step", lambda *a, **k: ran.set())
    cli.start_network_watch(SimpleNamespace(home=tmp_path, runtipi_root=tmp_path))
    deadline = time.time() + 5
    while not steps and time.time() < deadline:
        time.sleep(0.01)
    with restore_lock.replacing(tmp_path) as hold:
        t = threading.Thread(target=steps[0], args=(True,))
        t.start()
        assert not ran.wait(0.3)
        hold.release()
        assert ran.wait(5)       # not lost: it runs as soon as the data is in place
        t.join(5)


def test_connections_watch_waits_for_the_restore(tmp_path, monkeypatch):
    ran = threading.Event()
    monkeypatch.setattr(connections, "stock_tick", lambda c, rt: ran.set())
    monkeypatch.setattr(network, "connection_state", lambda c, rt: None)
    c = SimpleNamespace(home=tmp_path, runtipi_root=tmp_path)
    with restore_lock.replacing(tmp_path) as hold:
        t = threading.Thread(target=connections.step, args=(c, None, "", lambda: None, lambda: None))
        t.start()
        assert not ran.wait(0.3)
        hold.release()
        assert ran.wait(5)
        t.join(5)


def test_key_file_watch_and_hourly_updates_skip_a_restore(tmp_path, monkeypatch):
    touched = []
    monkeypatch.setattr(gateway_keys, "keep_private", lambda *a: touched.append("keys"))
    monkeypatch.setattr(app_updates, "mode", lambda home: "auto")
    monkeypatch.setattr(app_updates, "apply", lambda *a, **k: touched.append("updates") or {"started": True})
    c = SimpleNamespace(home=tmp_path, runtipi_root=tmp_path)
    with restore_lock.replacing(tmp_path):
        gateway_keys.watch_step(c)
        assert app_updates.apply_if_auto(c, is_busy=lambda: False)["skipped"] == "restore"
    assert not touched
    gateway_keys.watch_step(c)
    assert app_updates.apply_if_auto(c, is_busy=lambda: False)["started"]
    assert touched == ["keys", "updates"]


def test_import_and_undo_hold_the_lock_until_the_data_is_in_place(world, monkeypatch):
    """Every app archived, replaced or compared under the lock; every app started again after it."""
    root, seen = world["new"].box().runtipi_root, {"swap": [], "digest": [], "start": []}
    put_back, digest, start = restore._put_back, restore.box_digest, type(world["new"].rt).start
    monkeypatch.setattr(restore, "_put_back", lambda *a, **k: seen["swap"].append(_free(root)) or put_back(*a, **k))
    monkeypatch.setattr(restore, "box_digest", lambda *a, **k: seen["digest"].append(_free(root)) or digest(*a, **k))
    monkeypatch.setattr(type(world["new"].rt), "start", lambda *a: seen["start"].append(_free(root)) or start(*a))
    _import(world)
    code, rep = _cli(world["new"].box(), "undo")
    assert code == 0, rep
    assert seen["swap"] and not any(seen["swap"])
    assert seen["digest"] == [False, False]
    assert seen["start"] and all(seen["start"])
    assert _free(root)


def test_import_that_cannot_get_the_lock_changes_nothing(world, monkeypatch):
    monkeypatch.setattr(restore_lock, "WAIT_S", 0)
    monkeypatch.setattr(restore, "_replacing", lambda box: restore_lock.replacing(box.runtipi_root, timeout=0))
    out, _ = _export(world)
    box = world["new"].box()
    before = restore.box_digest(box)
    with restore_lock.no_restore(box.runtipi_root):
        code, rep = _cli(box, "import", str(out), "--key-file", str(world["keyfile"]), "--yes")
    assert code == 1 and "nothing was changed" in rep["error"]
    assert not (box.home / "restores").exists()
    assert restore.box_digest(box) == before


def _add_kept_app(world):
    new = world["new"]
    root = new.box().runtipi_root
    app_id, store = KEPT.split(":")
    package = root / "apps" / store / app_id
    package.mkdir(parents=True)
    (package / "config.json").write_text(json.dumps({"id": app_id, "tipi_version": 1, "version": "1.0.0"}))
    override = root / "user-config" / store / app_id / "docker-compose.yml"
    override.parent.mkdir(parents=True)
    override.write_text("before\n")
    override.chmod(0o640)
    data = root / "app-data" / store / app_id
    (data / "data").mkdir(parents=True)
    (data / "data" / "app.db").write_text("one")
    new.rt.add(KEPT)
    return override, data


def test_undo_puts_back_the_wiring_of_an_app_outside_the_backup(world):
    """That app runs on: the watch rewrites its connection files for the restored apps, and it writes its own data."""
    override, data = _add_kept_app(world)
    rep = _import(world)
    assert "mine" in rep["plan"]["leave"]
    override.write_text("after\n")
    (data / "wizard").mkdir()
    (data / "wizard" / "grants.json").write_text("{}")
    (data / "data" / "app.db").write_text("two")
    (data / "data" / "new.log").write_text("line")
    code, rep = _cli(world["new"].box(), "undo")
    # the folder itself is new: only the files are put back, so the comparison still names this app
    assert override.read_text() == "before\n" and override.stat().st_mode & 0o777 == 0o640
    assert not (data / "wizard" / "grants.json").exists()
    assert (data / "data" / "app.db").read_text() == "two"
    assert code == 1 and rep["differences"]["where"] == {"app:mine": 1}, rep
    os.rmdir(data / "wizard")
    code, rep = _cli(world["new"].box(), "undo")
    assert code == 0 and rep["digest_match"], rep


def _override(root, app_id, link):
    path = root / "user-config" / "wizardapps" / app_id / "docker-compose.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# mine\nservices:\n  web:\n    environment:\n      A: '1'\n")
    network.write_overlay(path, {"services": {"web": {link: None}},
                                 "networks": {link: {"name": link, "external": True}}})
    return path


def test_an_app_the_import_installs_does_not_ask_for_the_old_boxs_networks(world, monkeypatch):
    """They don't exist here, and the watch that would make them waits for the import: the install would fail."""
    old, new = world["old"].box().runtipi_root, world["new"].box().runtipi_root
    _override(old, "notes-app", "wizard-link-notes-app--old")
    _override(old, "files-app", "wizard-link-files-app--old")
    here = _override(new, "files-app", "wizard-link-files-app--here")
    before, installed, install = here.read_text(), {}, type(world["new"].rt).install

    def look(rt, urn, form=None):
        path = new / "user-config" / "wizardapps" / urn.split(":")[0] / "docker-compose.yml"
        installed[urn] = path.read_text() if path.is_file() else None
        return install(rt, urn, form)
    monkeypatch.setattr(type(world["new"].rt), "install", look)
    _import(world)
    want = "# mine\nservices:\n  web:\n    environment:\n      A: '1'\n"
    assert installed["notes-app:wizardapps"] == want
    assert (new / "user-config/wizardapps/notes-app/docker-compose.yml").read_text() == want
    assert here.read_text() == before       # an app this box had keeps its own wiring


def test_undo_after_an_app_that_was_removed_before_came_back(world):
    """`wam uninstall` leaves its user-config folder: the override that came with the import goes again."""
    old, new = world["old"].box().runtipi_root, world["new"].box().runtipi_root
    _override(old, "notes-app", "wizard-link-notes-app--old")
    left = new / "user-config" / "wizardapps" / "notes-app"
    left.mkdir(parents=True)
    (left / "app.env").write_text("NOTES_EXTRA=1\n")
    _import(world)
    assert (left / "docker-compose.yml").is_file()
    code, rep = _cli(world["new"].box(), "undo")
    assert code == 0 and rep["digest_match"], rep
    assert [p.name for p in left.iterdir()] == ["app.env"]


def test_a_real_mismatch_names_the_apps(world, monkeypatch, capsys):
    from wam.backup import cli as bcli
    _import(world)
    new = world["new"]
    box = new.box()
    digest = restore.box_digest

    def late_write(b, *a, **k):
        (b.runtipi_root / "app-data/wizardapps/files-app/data").mkdir(parents=True, exist_ok=True)
        (b.runtipi_root / "app-data/wizardapps/files-app/data/late.txt").write_text("written while it was put back")
        return digest(b, *a, **k)
    monkeypatch.setattr(restore, "box_digest", late_write)
    monkeypatch.setattr(type(box), "registry_rows", lambda self: {"files-app": {"id": "files-app", "name": "Files"}})
    assert bcli.main(["undo"], box=box) == 1
    err = capsys.readouterr().err
    assert "error: None" not in err and "Files (files-app): " in err and "changed" in err
    assert "wam backup undo" in err
    _, j = restore.last_restore(box)
    assert j["status"] == "undo-failed" and j["undo_differences"]["where"]["app:files-app"] >= 1


def test_an_app_that_is_just_restarting_is_waited_for_and_stopped():
    """Its containers are up: replacing its data without a stop left Messenger's database broken on a real box."""
    calls, states = [], ["restarting", "running"]
    box = SimpleNamespace(app_status=lambda urn: states[0], rt=SimpleNamespace(stop=lambda urn: calls.append("stop")))

    def wait_status(urn, want, timeout=0, not_in=None):
        calls.append("settle" if not_in else "stopped")
        return "running" if not_in else "stopped"
    box.wait_status = wait_status
    assert restore._stop_app(box, "x:y") == "stopped"
    assert calls == ["settle", "stop", "stopped"]
    calls.clear()
    box.wait_status = lambda urn, want, timeout=0, not_in=None: "restarting" if not_in else wait_status(urn, want)
    assert restore._stop_app(box, "x:y") == "stopped"       # a status nothing ever settles
    assert calls == ["stop", "stopped"]
