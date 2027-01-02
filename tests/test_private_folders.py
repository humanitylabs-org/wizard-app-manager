"""The Claude sign-in folder stays private on stock Runtipi, which opens app data to everyone (claude-connection#48)."""
import json
import os
import shutil
import stat
import subprocess
import time
from types import SimpleNamespace

import pytest

from wam import app_rename, cli, private_folders, restore_lock

DIRS = ["", "projects", "projects/-opt-data", "sessions", "sessions/s1"]
FILES = [".credentials.json", ".claude.json", "projects/-opt-data/a.jsonl", "sessions/s1/state.json"]


def paint(folder, mode):
    """What Runtipi does to an app's data folder."""
    for rel in DIRS + FILES:
        os.chmod(folder / rel, mode)


def opened(folder):
    want = {**{d: 0o700 for d in DIRS}, **{f: 0o600 for f in FILES}}
    return [rel for rel, mode in want.items() if stat.S_IMODE((folder / rel).stat().st_mode) != mode]


@pytest.fixture
def box(tmp_path, monkeypatch):
    if not shutil.which("node"):
        pytest.skip("needs node (the runtipi container has it)")
    root = tmp_path / "runtipi"
    folder = root / "app-data/wizardapps/wizard-claude/data/claude"
    for d in DIRS:
        (folder / d).mkdir(parents=True)
    for f in FILES:
        (folder / f).write_text("made up")
    recipe = root / "apps/wizardapps/wizard-claude/config.json"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(json.dumps({"id": "wizard-claude", "uid": 1000, "gid": 1000}))
    paint(folder, 0o777)
    calls = []

    def sh(script, *args, stdin=None, timeout=600):   # the runtipi container, here
        calls.append(args[1:])
        return subprocess.run(["sh", "-c", script, "_", *args], capture_output=True, timeout=timeout)

    class Files:
        def __init__(self, r):
            self.root = r

        def _inner(self, p):
            return str(p)
    monkeypatch.setattr(app_rename, "_sh", sh)
    monkeypatch.setattr(private_folders, "RuntipiFiles", Files)
    return SimpleNamespace(home=tmp_path / "home", runtipi_root=root, folder=folder, calls=calls, recipe=recipe)


def test_an_opened_sign_in_folder_is_closed_at_every_depth(box):
    content = (box.folder / FILES[0]).stat()
    assert private_folders.close(box.runtipi_root) == ["wizard-claude"]
    assert opened(box.folder) == []
    after = (box.folder / FILES[0]).stat()
    assert (after.st_uid, after.st_ino, after.st_size) == (content.st_uid, content.st_ino, content.st_size)
    assert box.calls == [(str(box.folder), str(box.recipe))]
    # Closed already: one lstat, nothing asked of the runtipi container.
    assert private_folders.close(box.runtipi_root) == [] and len(box.calls) == 1


def test_a_folder_only_others_can_look_into_is_closed_too(box):
    paint(box.folder, 0o755)   # as Docker makes a missing bind folder
    assert private_folders.close(box.runtipi_root) == ["wizard-claude"] and opened(box.folder) == []


def test_it_waits_until_runtipi_is_done_opening_the_folder(box):
    """Runtipi opens the folder first and then what is in it, one by one, while wam already closes it."""
    os.chmod(box.folder / FILES[-1], 0o600)
    slow = subprocess.Popen(["sh", "-c", 'sleep 0.35; chmod 777 "$1"', "_", str(box.folder / FILES[-1])])
    private_folders.close(box.runtipi_root)
    slow.wait()
    assert opened(box.folder) == []


def test_links_are_never_followed(box, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    (outside / "file").write_text("x")
    os.chmod(outside / "file", 0o644)
    (box.folder / "dir-link").symlink_to(outside)
    (box.folder / "link").symlink_to(outside / "file")
    private_folders.close(box.runtipi_root)
    assert opened(box.folder) == []
    # the folder itself, or one above it, swapped for a link
    data = box.folder.parent
    data.rename(tmp_path / "moved")
    (outside / "claude").mkdir(mode=0o755)
    data.symlink_to(outside)
    private_folders.close(box.runtipi_root)
    modes = [stat.S_IMODE(p.stat().st_mode) for p in (outside, outside / "file", outside / "claude")]
    assert modes == [0o755, 0o644, 0o755]


def test_no_claude_app_asks_nothing(box):
    shutil.rmtree(box.folder)
    assert private_folders.close(box.runtipi_root) == [] and box.calls == []


def as_root(box, text):
    """Run the close as a (made-up) root over a root-owned tree, and return who owns what after it."""
    box.recipe.write_text(text)
    fake = """const fs0 = require('fs'), owners = new Map(), real = { fstatSync: fs0.fstatSync, lstatSync: fs0.lstatSync };
for (const k of ['fstatSync', 'lstatSync']) fs0[k] = (...a) => {
  const st = real[k](...a); st.uid = owners.get(st.ino) ?? 0; return st; };
fs0.fchownSync = (fd, uid, gid) => owners.set(real.fstatSync(fd).ino, uid + gid / 10000);
process.on('exit', () => console.error(JSON.stringify([...owners.values()])));
"""
    return subprocess.run(["node", "-e", fake + private_folders.CLOSE, "--", str(box.folder), str(box.recipe)],
                          capture_output=True, text=True, timeout=60)


def test_what_is_roots_goes_to_the_apps_user(box):
    """Docker makes the folder as root's, and Runtipi's restore every folder in it."""
    r = as_root(box, '{"uid": 1000, "gid": 1001}')
    assert r.returncode == 0 and opened(box.folder) == []
    assert json.loads(r.stderr) == [1000.1001] * len(DIRS + FILES)


@pytest.mark.parametrize("text", ["", "[]", "null", '{"uid": "1000", "gid": 1000}', '{"uid": true, "gid": true}'])
def test_a_root_folder_is_left_open_when_the_recipe_names_no_user(box, text):
    """Closed, the app could not use its own sign-in any more; the watch tries again."""
    r = as_root(box, text)
    assert r.returncode == 4 and "names no user" in r.stderr
    assert sorted(opened(box.folder)) == sorted(DIRS + FILES)


class Runtipi:
    """Stock Runtipi: a start or restart opens everything in the app's data folder."""
    def __init__(self, folder):
        self.folder = folder

    def app(self, urn):
        return {"app": {"status": "running"}}

    def restart(self, urn):
        paint(self.folder, 0o777)

    start = restart

    def stop(self, urn):
        pass

    def wait_status(self, urn, want, timeout):
        return "running" if "running" in want else "stopped"


@pytest.mark.parametrize("verb,app,closed", [("start", "wizard-claude", True), ("restart", "wizard-claude:wizardapps", True),
                                             ("stop", "wizard-claude", False), ("restart", "movies", False),
                                             ("restart", "wizard-claude:other-store", False)])
def test_a_start_or_restart_ends_with_a_private_folder(box, monkeypatch, verb, app, closed):
    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=lambda s: None, time=time.time, monotonic=time.monotonic))
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root, runtipi=lambda: Runtipi(box.folder))
    assert "error" not in cli.app_lifecycle(c, verb, app)
    assert (opened(box.folder) == []) is closed


def test_the_serve_watch_closes_it_but_not_during_a_restore(box, capsys):
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root)
    with restore_lock.replacing(box.runtipi_root):
        assert private_folders.watch_step(c) == private_folders.WATCH_EVERY_S and opened(box.folder)
    assert private_folders.watch_step(c) == private_folders.WATCH_EVERY_S and opened(box.folder) == []
    assert "private again" in capsys.readouterr().out


def test_the_serve_watch_survives_a_failure_and_a_restart_does_too(box, monkeypatch, capsys):
    monkeypatch.setattr(app_rename, "_sh", lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"no runtipi"))
    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=lambda s: None, time=time.time, monotonic=time.monotonic))
    c = SimpleNamespace(home=box.home, runtipi_root=box.runtipi_root, runtipi=lambda: Runtipi(box.folder))
    assert private_folders.watch_step(c) == private_folders.WATCH_RETRY_S
    assert "still open" in capsys.readouterr().err
    assert "error" not in cli.app_lifecycle(c, "restart", "wizard-claude")
    assert "not private yet" in capsys.readouterr().err


def test_wam_serve_starts_the_watch():
    src = open(cli.__file__).read()
    serve = src[src.index('elif args.cmd == "serve":'):]
    assert "private_folders.start_watch(c)" in serve[:serve.index("srv.serve_forever()")]


def test_both_runtipi_bases_close_the_same_folders():
    """The App Manager fork closes them itself (PRIVATE_APP_FOLDERS)."""
    ts = open("packages/backend/src/modules/apps/app-files-manager.ts").read()
    line = next(x for x in ts.splitlines() if x.startswith("export const PRIVATE_APP_FOLDERS"))
    for app, folder in private_folders.FOLDERS.items():
        assert f"'{app}': '{folder}'" in line
    assert line.count("': '") == len(private_folders.FOLDERS)
