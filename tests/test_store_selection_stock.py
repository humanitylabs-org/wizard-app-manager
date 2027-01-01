"""#1987: on stock Runtipi `repos/wizardapps` is root's. A Store install, Update and a failed one must work there, and a
failed one must leave the store's own recipe as it was. The store folder here really is read-only for this user; only
the stand-in for the runtipi container (`app_rename._sh`) may write in it."""
import contextlib
import http.server
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from wam import app_rename, app_updates as au, cli, private, recipe_dir, registry, runtipi, store_selection as ss
from wam.runtipi import RuntipiError

NEW, OLD = "a" * 40, "c" * 40
REPO = "org/demo"
PIN = ".wizard-selection"
pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")


def _files(d):
    return {p.name: p.read_text() for p in sorted(d.iterdir())} if d.is_dir() else None


def _lock(apps, mode):
    for d in (apps, *(p for p in apps.iterdir() if p.is_dir())):
        d.chmod(mode)


@pytest.fixture
def box(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "runtipi"
    apps = root / "repos/wizardapps/apps"
    store, live = apps / "demo", root / "apps/wizardapps/demo"
    store.mkdir(parents=True)
    home.mkdir()
    (home / "stock-runtipi.json").write_text('{"on": true}')
    monkeypatch.delenv("WIZARD_STOCK_RUNTIPI", raising=False)
    for name, text in {"config.json": '{"tipi_version": 3}', ".wizard-commit": OLD,
                       ".wizard-source": json.dumps({"repo": REPO, "source": "stock-store"})}.items():
        (store / name).write_text(text)
    b = SimpleNamespace(store=store, live=live, apps=apps, asked=[], down=False, installed=set(),
                        c=SimpleNamespace(home=home, runtipi_root=root, index="https://index.test", runtipi=lambda: None))

    one = threading.Lock()

    def as_root(script, *args, stdin=None, timeout=600):
        if b.down:
            raise subprocess.TimeoutExpired("docker", timeout)
        b.asked.append(args[0])
        with one:   # the hold (#2013) writes from its own thread
            _lock(apps, 0o755)
            try:
                return subprocess.run(["sh", "-c", script, "_", str(root) + args[0].removeprefix("/data"), *args[1:]],
                                      input=stdin, capture_output=True)
            finally:
                _lock(apps, 0o555)

    def prepare(root_, slug, repo, **kw):
        assert kw["stock"] is True
        tmp = recipe_dir.staging(store)
        tmp.mkdir(parents=True)
        (tmp / "config.json").write_text('{"tipi_version": 4}')
        (tmp / ".wizard-commit").write_text(NEW)
        (tmp / ".wizard-source").write_text(json.dumps({"repo": repo, "source": kw["source"]}))
        (tmp / PIN).write_text(json.dumps({"repo": repo, "commit": NEW}))
        recipe_dir.replace(tmp, store)
        return {"id": "demo"}

    def lands(*a, **k):
        live.mkdir(parents=True, exist_ok=True)
        for name, text in _files(store).items():
            (live / name).write_text(text)
        b.installed.add("demo")
        return {"status": "running"}
    b.lands = lands
    monkeypatch.setattr(app_rename, "_sh", as_root)
    monkeypatch.setattr(private, "prepare", prepare)
    monkeypatch.setattr(cli, "installed_ids", lambda rt: set(b.installed))
    monkeypatch.setattr(cli, "install", lands)
    monkeypatch.setattr(cli, "app_update", lands)
    monkeypatch.setattr(cli, "write_registry", lambda c: None)
    monkeypatch.setattr(registry, "app_meta", lambda *a: {"repo": REPO})
    monkeypatch.setattr(au, "store_update", lambda c, app, update, **k: update())
    monkeypatch.setattr(au, "_release_managed_strict", lambda: set())
    _lock(apps, 0o555)
    yield b
    _lock(apps, 0o755)


def _run(b, operation, source="standard"):
    if operation != "install":
        b.installed.add("demo")
        b.live.mkdir(parents=True)
        (b.live / ".wizard-source").write_text(json.dumps({"repo": REPO, "source": source}))
        (b.live / ".wizard-commit").write_text(OLD)
    return ss.execute(b.c, "demo", {"source": source, "repo": REPO, "commit": NEW, "operation": operation, "entry": {}})


@pytest.mark.parametrize("operation", ["install", "update"])
def test_a_store_install_and_update_land_and_leave_no_pin(box, operation):
    assert _run(box, operation)["status"] == "running"
    assert (box.live / ".wizard-commit").read_text() == NEW
    assert not (box.store / PIN).exists()


def test_an_installed_app_is_not_called_failed_when_its_pin_cannot_be_dropped(box, monkeypatch):
    def install(*a, **k):
        box.down = True
        return box.lands()
    monkeypatch.setattr(cli, "install", install)
    assert _run(box, "install")["status"] == "running"
    assert (box.store / PIN).exists()
    box.down = False   # the next update check tries again
    row = [{"app": {"appName": "demo", "appStoreSlug": "wizardapps", "status": "running"}}]
    assert au.unpin_standard_all(box.c.runtipi_root, "wizardapps", row) == ["demo"]
    assert not (box.store / PIN).exists()


@pytest.mark.parametrize("source", ["standard", "link"])
@pytest.mark.parametrize("listed", [True, False])
def test_a_failed_install_leaves_the_store_folder_as_it_was(box, monkeypatch, source, listed):
    if not listed:   # an app the store does not have
        recipe_dir.remove(box.store)
    before = _files(box.store)
    monkeypatch.setattr(cli, "install", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no such image")))
    with pytest.raises(RuntimeError, match="no such image"):
        _run(box, "install", source)
    assert _files(box.store) == before and [p.name for p in box.apps.iterdir()] == (["demo"] if listed else [])


def test_a_failed_install_drops_the_pin_an_earlier_one_left(box, monkeypatch):
    before = _files(box.store)
    recipe_dir.write_file(box.store, PIN, json.dumps({"repo": REPO, "commit": "d" * 40}))
    monkeypatch.setattr(cli, "install", lambda *a, **k: (_ for _ in ()).throw(SystemExit("needs a key")))
    with pytest.raises(SystemExit, match="needs a key"):
        _run(box, "install")
    assert _files(box.store) == before


def test_a_store_refreshed_meanwhile_keeps_its_newer_recipe(box, monkeypatch):
    def install(*a, **k):   # Runtipi pulled the store: tracked files are its own again, the pin is not one of them
        recipe_dir.write_file(box.store, ".wizard-commit", "e" * 40)
        raise RuntimeError("failed")
    monkeypatch.setattr(cli, "install", install)
    with pytest.raises(RuntimeError):
        _run(box, "install")
    assert (box.store / ".wizard-commit").read_text() == "e" * 40 and not (box.store / PIN).exists()


def test_the_real_error_shows_when_the_folder_cannot_be_put_back(box, monkeypatch, capsys):
    def install(*a, **k):
        box.down = True
        raise RuntimeError("no such image")
    monkeypatch.setattr(cli, "install", install)
    with pytest.raises(RuntimeError, match="no such image"):
        _run(box, "install")
    assert "could not be put back" in capsys.readouterr().err


@pytest.mark.parametrize("how", ["refused", "needs a setting", "rolled back"])
def test_an_update_that_did_not_happen_leaves_the_store_folder_as_it_was(box, monkeypatch, how):
    before = _files(box.store)
    if how == "refused":
        monkeypatch.setattr(au, "store_refusal", lambda *a: "failed its check lately")
    elif how == "needs a setting":
        monkeypatch.setattr(cli, "app_update", lambda *a, **k: (_ for _ in ()).throw(SystemExit("needs an API key")))
    else:
        monkeypatch.setattr(cli, "app_update", lambda *a, **k: {"error": "keeps crashing; kept 0.3.1"})
    if how == "rolled back":
        assert _run(box, "update")["error"]
    else:
        with pytest.raises(SystemExit):
            _run(box, "update")
    assert _files(box.store) == before


@pytest.mark.parametrize("pinned,stays", [("d" * 40, False), (OLD, True)])
def test_a_failed_update_keeps_only_a_pin_to_what_runs(box, monkeypatch, pinned, stays):
    """A pin to another commit is what an earlier failed try left: it would hold back every later release."""
    before = _files(box.store)
    pin = json.dumps({"repo": REPO, "commit": pinned})
    recipe_dir.write_file(box.store, PIN, pin)

    def fail(*a, **k):
        raise SystemExit("needs an API key")
    monkeypatch.setattr(cli, "app_update", fail)
    with pytest.raises(SystemExit):
        _run(box, "update")
    assert _files(box.store) == {**before, **({PIN: pin} if stays else {})}


def test_an_update_that_landed_but_reports_an_error_keeps_its_recipe(box, monkeypatch):
    """e.g. Runtipi's record lags (`stale_record`, no rollback): the older recipe would downgrade the app later."""
    monkeypatch.setattr(cli, "app_update", lambda *a, **k: {**box.lands(), "error": "record lags", "rolled_back": False})
    assert _run(box, "update")["error"] == "record lags"
    assert (box.store / ".wizard-commit").read_text() == NEW and not (box.store / PIN).exists()


def test_with_owner_grants_on_the_recipe_waits_for_the_owner(box, monkeypatch):
    (box.c.home / "app-manager.json").write_text('{"owner_host_access_grants": true}')
    monkeypatch.setattr(cli, "install", lambda *a, **k: (_ for _ in ()).throw(SystemExit("REFUSED")))
    with pytest.raises(SystemExit):
        _run(box, "install")
    assert (box.store / ".wizard-commit").read_text() == NEW and not (box.store / PIN).exists()


def test_wam_install_drops_a_stale_pin_there_too(box):
    recipe_dir.write_file(box.store, PIN, json.dumps({"repo": REPO, "commit": NEW}))
    assert cli.drop_stale_selection(box.c, "demo", OLD) is True
    assert not (box.store / PIN).exists() and set(box.asked) == {f"/data/repos/wizardapps/apps/demo/{PIN}"}


def test_on_the_app_manager_a_failed_install_only_drops_the_pin(box, monkeypatch):
    (box.c.home / "stock-runtipi.json").unlink()
    _lock(box.apps, 0o755)
    real = private.prepare
    monkeypatch.setattr(private, "prepare", lambda *a, **k: real(*a, stock=True, **k))
    monkeypatch.setattr(cli, "install", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("failed")))
    with pytest.raises(RuntimeError):
        _run(box, "install")
    assert (box.store / ".wizard-commit").read_text() == NEW and not (box.store / PIN).exists()
    assert box.asked == []


@pytest.mark.parametrize("source,pinned", [("standard", False), ("link", True)])
def test_a_failed_install_keeps_its_own_error_when_runtipi_does_not_answer(box, monkeypatch, capsys, source, pinned):
    """A link pin stays: the app may be installed, and only the pin holds it to the version the owner chose."""
    def install(*a, **k):
        monkeypatch.setattr(cli, "installed_ids", lambda rt: (_ for _ in ()).throw(RuntipiError("-> 429")))
        raise RuntimeError("no such image")
    monkeypatch.setattr(cli, "install", install)
    with pytest.raises(RuntimeError, match="no such image"):
        _run(box, "install", source)
    assert (box.store / PIN).exists() is pinned and "did not say whether demo is installed" in capsys.readouterr().err


def test_a_store_refreshed_meanwhile_that_installs_its_own_version_leaves_no_pin(box, monkeypatch):
    def install(*a, **k):   # Runtipi pulled the store while a dependency installed: its own recipe is what lands
        recipe_dir.write_file(box.store, ".wizard-commit", OLD)
        return box.lands()
    monkeypatch.setattr(cli, "install", install)
    with pytest.raises(ValueError, match="did not match the selection"):
        _run(box, "install")
    assert not (box.store / PIN).exists()


def test_a_failed_update_drops_its_pin_when_the_registry_cannot_be_written(box, monkeypatch):
    before = _files(box.store)
    monkeypatch.setattr(cli, "app_update", lambda *a, **k: {"error": "keeps crashing; kept 0.3.1"})
    monkeypatch.setattr(cli, "write_registry", lambda c: (_ for _ in ()).throw(RuntipiError("down")))
    with pytest.raises(RuntipiError):
        _run(box, "update")
    assert _files(box.store) == before


def test_a_release_managed_app_keeps_its_pin_when_runtipi_does_not_answer(box, monkeypatch):
    def install(*a, **k):
        monkeypatch.setattr(cli, "installed_ids", lambda rt: (_ for _ in ()).throw(RuntipiError("down")))
        raise RuntimeError("no such image")
    monkeypatch.setattr(cli, "install", install)
    monkeypatch.setattr(au, "_release_managed_strict", lambda: {"demo"})
    with pytest.raises(RuntimeError, match="no such image"):
        _run(box, "install")
    assert (box.store / PIN).exists()


@pytest.fixture
def throttled(monkeypatch):
    """A real server that answers 429 `left` times, then 200; wam's sleeps are only written down."""
    t = SimpleNamespace(left=0, seen=[], slept=[])

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            t.seen.append(self.rfile.read(int(self.headers["Content-Length"])))
            t.left -= 1
            self.send_response(429 if t.left >= 0 else 200)
            if t.left >= 0:
                self.send_header("Retry-After", "20")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(runtipi, "time", SimpleNamespace(time=time.time, sleep=t.slept.append))
    t.rt = runtipi.Runtipi(f"http://127.0.0.1:{srv.server_port}", "secret")
    yield t
    srv.shutdown()
    srv.server_close()


def test_too_many_requests_is_waited_out(throttled):
    throttled.left = 2
    assert throttled.rt.req("POST", "/x", {"a": 1}) == {"ok": True}
    assert throttled.slept == [20, 20] and throttled.seen == [b'{"a": 1}'] * 3


def test_too_many_requests_for_over_a_minute_is_an_error(throttled):
    throttled.left = 99
    with pytest.raises(RuntipiError, match="-> 429:"):
        throttled.rt.req("POST", "/x", {"a": 1})
    assert throttled.slept == [20, 20, 20]


def test_a_caller_with_a_short_timeout_hears_too_many_requests_at_once(throttled):
    """e.g. the page the owner sees while an app restarts (owner_edge asks with 3 s)."""
    throttled.left = 1
    with pytest.raises(RuntipiError, match="-> 429:"):
        throttled.rt.req("POST", "/x", {"a": 1}, timeout=3)
    assert throttled.slept == []


# ---------------------------------------------------------------- #2013: Runtipi refreshes its store meanwhile

def _refresh():
    """What stock Runtipi's store download does to the folder: its own files are back, the pin is not one of them."""
    for name, text in {".wizard-commit": OLD, "config.json": '{"tipi_version": 3}'}.items():
        app_rename.rt_write(f"/data/repos/wizardapps/apps/demo/{name}", text.encode())


def _until(ok, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with contextlib.suppress(OSError):   # the folder is being swapped
            if ok():
                return True
        time.sleep(0.02)
    return False


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(recipe_dir, "HOLD_SECONDS", 0.02)
    monkeypatch.setattr(recipe_dir, "own", lambda dst: False)   # also while the stand-in has the folder unlocked


def _git(b, there=True):
    head = b.c.runtipi_root / "repos/wizardapps/.git/HEAD"
    head.parent.mkdir(exist_ok=True)
    head.write_text("ref: refs/heads/stock\n") if there else head.unlink()


@pytest.mark.parametrize("operation", ["install", "update"])
def test_the_selected_release_lands_across_a_store_refresh(box, quick, monkeypatch, operation):
    _git(box)
    chosen = {}

    def slow(*a, **k):   # its dependencies, or the update's backup, take minutes: two refreshes go by
        chosen.update(_files(box.store))
        for _ in range(2):
            _refresh()
            assert _until(lambda: _files(box.store) == chosen)
        return box.lands()
    monkeypatch.setattr(cli, "install" if operation == "install" else "app_update", slow)
    assert _run(box, operation)["status"] == "running"
    assert (box.live / ".wizard-commit").read_text() == NEW
    assert json.loads((box.live / "config.json").read_text())["tipi_version"] == 4
    assert not (box.store / PIN).exists()


def test_one_replaced_file_is_enough_to_put_the_recipe_back(box, quick):
    """Runtipi replaces file by file: the right commit beside another compose file is not the chosen release."""
    _git(box)
    before = _files(box.store)
    with recipe_dir.held(box.c.home, box.store):
        recipe_dir.write_file(box.store, "config.json", '{"tipi_version": 99}')
        assert _until(lambda: _files(box.store) == before)
    recipe_dir.write_file(box.store, "config.json", '{"tipi_version": 99}')   # the hold ended: the store's own again
    time.sleep(0.2)
    assert _files(box.store) != before


def test_nothing_is_written_while_the_store_is_downloaded_anew(box, quick):
    """Runtipi deletes the whole store after a failed pull; a folder made then would stop its new download."""
    _git(box)
    before = _files(box.store)
    with recipe_dir.held(box.c.home, box.store):
        _git(box, there=False)
        recipe_dir.remove(box.store)
        time.sleep(0.2)
        assert not box.store.exists()
        _git(box)
        assert _until(lambda: _files(box.store) == before)


def test_the_hold_goes_on_after_a_write_that_failed(box, quick, capsys):
    _git(box)
    before = _files(box.store)
    with recipe_dir.held(box.c.home, box.store):
        recipe_dir.write_file(box.store, "config.json", "{}")
        box.down = True
        time.sleep(0.1)
        box.down = False
        assert _until(lambda: _files(box.store) == before)
    assert capsys.readouterr().err.count("not checked against") <= 1


def test_the_app_manager_needs_no_hold(box, monkeypatch):
    (box.c.home / "stock-runtipi.json").unlink()
    monkeypatch.setattr(recipe_dir, "keep", lambda d: pytest.fail("nothing to keep"))
    with recipe_dir.held(box.c.home, box.store):
        pass
