"""#1835: SQLite deletes a database's -shm/-wal when its last connection closes. One that vanished between listing a
folder and looking at it ended the whole backup (`FileNotFoundError: kanban.db-shm`). A backup reads live folders:
what is gone is passed over, and everything that is still there is in the backup."""
import io
import os
import shutil
import sqlite3
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from test_backup_flow import isolated, world  # noqa: E402,F401
from wam.backup import bundle, capture, crypto, filesystem as datafs, fmt  # noqa: E402

AGENT_ZIP = "agents/hermes/hermes-backup.zip"


@pytest.fixture
def vanish(monkeypatch):
    """vanish(path, at): the entry is really deleted right before the backup looks at it (`lstat`) or opens it
    (`open`), after its folder was listed. Returns the list of paths deleted that way."""
    doomed, gone = {"lstat": set(), "open": set()}, []

    def hook(op):
        real = getattr(datafs, op)

        def call(path, *a, **kw):
            if str(path) in doomed[op]:
                doomed[op].discard(str(path))
                shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)
                gone.append(str(path))
            return real(path, *a, **kw)
        monkeypatch.setattr(datafs, op, call)
    hook("lstat")
    hook("open")

    def add(path, at="lstat"):
        assert os.path.exists(path)
        doomed[at].add(str(path))
        return gone
    return add


def _kanban(home: Path) -> Path:
    db = home / "kanban.db"
    c = sqlite3.connect(db)
    c.execute("create table tasks(title text)")
    c.executemany("insert into tasks values (?)", [(f"task {i}",) for i in range(50)])
    c.commit()
    c.close()
    return db


def _tasks(zip_bytes: bytes, tmp_path: Path) -> tuple[str, int]:
    f = tmp_path / "restored.db"
    f.write_bytes(zipfile.ZipFile(io.BytesIO(zip_bytes)).read("kanban.db"))
    c = sqlite3.connect(f)
    try:
        return c.execute("pragma integrity_check").fetchone()[0], c.execute("select count(*) from tasks").fetchone()[0]
    finally:
        c.close()


@pytest.mark.parametrize("scheduled", [True, False])
def test_backup_holds_the_database_when_its_helper_files_vanish(world, tmp_path, vanish, scheduled):  # noqa: F811
    old = world["old"]
    home = old.agent_homes["hermes-agent:wizardapps"]
    db = _kanban(home)
    helpers = [Path(f"{db}{s}") for s in ("-shm", "-wal")]
    for h in helpers:
        h.write_bytes(b"")
        gone = vanish(h)
    out = io.BytesIO()
    if scheduled:
        res = capture.export(old.box(), plain_stream=out)
        with tarfile.open(fileobj=io.BytesIO(out.getvalue()), mode="r:") as t:
            z = t.extractfile(AGENT_ZIP).read()
    else:
        file, key = tmp_path / "x.wizardbackup", crypto.new_recovery_key()
        res = capture.export(old.box(), file, keys=fmt.Keys(recovery=[key]))
        with file.open("rb") as f, tarfile.open(fileobj=fmt.open_reader(f, fmt.Keys(recovery=[key])), mode="r|") as t:
            z = next(t.extractfile(m).read() for m in t if m.name == AGENT_ZIP)
    assert sorted(gone) == sorted(map(str, helpers))
    assert res["ok"] and "hermes" in res["agents"] and res["warnings"] == []
    assert _tasks(z, tmp_path) == ("ok", 50)


def test_tree_copy_passes_over_what_vanishes(tmp_path, vanish):
    root = tmp_path / "tree"
    for rel in ("a.txt", "listed.txt", "opened.txt", "gone/x.txt", "kept/y.txt"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel)
    vanish(root / "listed.txt")
    vanish(root / "gone")
    gone = vanish(root / "opened.txt", at="open")
    out = io.BytesIO()
    bw = bundle.BundleWriter(out)
    res = bw.add_tree("files", root)
    bw.finish()
    assert len(gone) == 3
    with tarfile.open(fileobj=io.BytesIO(out.getvalue())) as t:
        got = {m.name: t.extractfile(m).read().decode() for m in t if m.isreg() and m.name.startswith("files/")}
        names = t.getnames()
    assert got == {"files/a.txt": "a.txt", "files/kept/y.txt": "kept/y.txt"}
    assert res["count"] == 2 and "files/gone" not in names


def test_folder_that_vanishes_between_the_walk_and_the_copy(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    (root / "gone").mkdir(parents=True)
    (root / "a.txt").write_text("a")
    real = datafs.lstat
    looks = []

    def lstat(p):
        if Path(p).name == "gone":
            looks.append(p)
            if len(looks) == 3:         # the walk, the link check, then the copy's own look
                os.rmdir(p)
        return real(p)
    monkeypatch.setattr(datafs, "lstat", lstat)
    bw = bundle.BundleWriter(io.BytesIO())
    assert bw.add_tree("files", root)["count"] == 1
    assert "files/gone" not in bw.sums


def test_an_entry_that_exists_but_cannot_be_read_still_fails(tmp_path, monkeypatch):
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/secret").write_text("x")

    def denied(p):
        raise PermissionError(13, "denied", str(p))
    monkeypatch.setattr(datafs, "lstat", denied)
    with pytest.raises(PermissionError):
        list(datafs.walk(tmp_path / "tree"))
    assert list(datafs.walk(tmp_path / "tree", skip_denied=True)) == []
