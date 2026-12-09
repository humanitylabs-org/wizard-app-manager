"""#1492: a scheduled run reads each agent's SQLite databases straight into the restic stream (a read transaction
held while the pages stream, WAL frames applied on the way) and every file of the agent straight from its home, so
the work folder holds no copy of a database and no zip of small files: the run's extra disk stays small, whatever the
size of the agent's history, and a box with less free disk than its state.db still backs up."""
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import textwrap
import threading
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from backup_fakes import HERMES_MODS, make_fresh, make_source, write_tools  # noqa: E402
from wam.backup import capture, crypto, keys as keylib, restic, snapshot  # noqa: E402
from wam.backup import cli as bcli  # noqa: E402
from wam.backup.box import HERMES_BACKUP_PATCH, HERMES_MAIN, DbStream, HermesError  # noqa: E402


def _restic_bin() -> str | None:
    p = os.environ.get("WAM_TEST_RESTIC") or shutil.which("restic")
    if p and (restic.version_of(p) or (0,)) >= restic.MIN_VERSION:
        return p
    return None


RESTIC = _restic_bin()
needs_restic = pytest.mark.skipif(not RESTIC, reason="no restic binary (set WAM_TEST_RESTIC)")
CODE = "import sys\n" + HERMES_BACKUP_PATCH + HERMES_MAIN


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for k, v in {"HOME": tmp_path / "proc-home", "WIZARD_OS_HOME": tmp_path / "proc-home/.wizard-os",
                 "RUNTIPI_ROOT": tmp_path / "proc-home/runtipi", "HERMES_HOME": tmp_path / "proc-home/.hermes",
                 "TMPDIR": tmp_path}.items():
        monkeypatch.setenv(k, str(v))
    for k in ("WIZARD_BACKUP_KEY", "WIZARD_BACKUP_PASSPHRASE"):
        monkeypatch.delenv(k, raising=False)


def _mods(tmp: Path) -> Path:
    mods = tmp / "mods"
    for rel, text in HERMES_MODS.items():
        p = mods / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
    return mods


def _history(path: Path, rows: int, blob: int = 2000, wal: bool = True) -> None:
    """A Hermes-like history database: sessions and messages, in WAL mode unless wal=False."""
    if path.exists():
        path.unlink()
    c = sqlite3.connect(path)
    c.execute("pragma journal_mode=" + ("wal" if wal else "delete"))
    c.execute("create table sessions(id integer primary key, title text)")
    c.execute("create table messages(id integer primary key, session int, body text)")
    c.execute("create index m_session on messages(session)")
    c.executemany("insert into sessions(title) values (?)", [(f"s{i}",) for i in range(rows // 10 + 1)])
    c.executemany("insert into messages(session, body) values (?, ?)",
                  [(i % (rows // 10 + 1), os.urandom(blob // 2).hex()) for i in range(rows)])
    c.commit()
    c.close()


def _counts(path: Path) -> tuple[str, int, int]:
    c = sqlite3.connect(path)
    try:
        return (c.execute("pragma integrity_check").fetchone()[0],
                c.execute("select count(*) from sessions").fetchone()[0],
                c.execute("select count(*) from messages").fetchone()[0])
    finally:
        c.close()


class _Helper:
    """The stream helper run the way the box runs it: the patched Hermes Python, requests on stdin."""

    def __init__(self, tmp: Path, home: Path, dbs: list, extra_env: dict | None = None) -> None:
        env = {**os.environ, "PYTHONPATH": str(_mods(tmp)), "HERMES_HOME": str(home),
               "WAM_BACKUP_STREAM_DBS": json.dumps(dbs), "WAM_BACKUP_STREAM_DIR": str(tmp), **(extra_env or {})}
        self.p = subprocess.Popen([sys.executable, "-c", CODE, "backup"], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = self.p.stdout.readline()
        while line and not line.startswith(b"wam-stream "):
            line = self.p.stdout.readline()
        assert line, self.p.stderr.read().decode()
        self.dbs = json.loads(line[len(b"wam-stream "):])

    def read(self, name: str) -> bytes:
        self.p.stdin.write(name.encode() + b"\n")
        self.p.stdin.flush()
        n, out = self.dbs[name]["size"], b""
        while len(out) < n:
            b = self.p.stdout.read(min(1 << 20, n - len(out)))
            assert b, self.p.stderr.read().decode()
            out += b
        return out

    def close(self) -> int:
        self.p.stdin.close()
        return self.p.wait(30)


@pytest.mark.parametrize("wal", [True, False])
def test_stream_helper_reads_a_consistent_database_while_it_is_written(tmp_path, wal):
    home = tmp_path / "home"
    home.mkdir()
    db = home / "state.db"
    _history(db, 4000, wal=wal)
    stop, wrote = threading.Event(), []

    def writer():                       # the agent keeps chatting while the backup reads its history
        c = sqlite3.connect(db, timeout=0.05)
        while not stop.is_set():
            try:
                c.execute("insert into messages(session, body) values (1, ?)", (os.urandom(800).hex(),))
                c.commit()
                wrote.append(1)
                if len(wrote) % 50 == 0 and wal:
                    c.execute("pragma wal_checkpoint(passive)")
            except sqlite3.OperationalError:
                c.rollback()            # rollback-journal mode: the backup's read lock holds writers back
            time.sleep(0.001)
        c.close()
    t = threading.Thread(target=writer)
    t.start()
    try:
        time.sleep(0.2)
        h = _Helper(tmp_path, home, [[str(db), "db0"], [str(home / "gone.db"), "db1"]])
        assert h.dbs["db1"] == "gone" and h.dbs["db0"]["wal"] is wal
        time.sleep(0.3)                 # more commits (and checkpoints) between the size and the read
        data = h.read("db0")
        assert h.close() == 0
    finally:
        stop.set()
        t.join()
    assert len(data) == h.dbs["db0"]["size"]
    out = tmp_path / "restored.db"
    out.write_bytes(data)
    ok, sessions, messages = _counts(out)
    assert ok == "ok" and sessions == 401 and messages >= 4000
    if wal:
        assert wrote, "the writer was never let through"
    assert not [p for p in tmp_path.iterdir() if p.is_file() and p.suffix not in (".db",)], "nothing left behind"


def test_stream_helper_applies_a_big_wal_spilled_to_disk(tmp_path):
    """WAL frames past the in-memory cap are kept in an unlinked file in the work folder, never left behind."""
    home = tmp_path / "home"
    home.mkdir()
    db = home / "state.db"
    _history(db, 500)
    tiny = tmp_path / "tiny"
    tiny.mkdir()
    _history(tiny / "t.db", 10)
    b = _Helper(tmp_path, tiny, [[str(tiny / "t.db"), "t"]])
    b.read("t")
    base_kb = int([x for x in Path(f"/proc/{b.p.pid}/status").read_text().splitlines()
                   if x.startswith("VmHWM:")][0].split()[1])
    assert b.close() == 0
    hold = sqlite3.connect(db)
    hold.execute("begin")
    hold.execute("select count(*) from messages").fetchone()         # blocks checkpoints: the WAL keeps growing
    c = sqlite3.connect(db)
    c.execute("pragma wal_autocheckpoint=0")
    c.executemany("insert into messages(session, body) values (2, ?)", [(os.urandom(1500).hex(),) for _ in range(3000)])
    c.commit()
    c.close()
    assert (home / "state.db-wal").stat().st_size > 8 << 20
    work = tmp_path / "work"
    work.mkdir()
    h = _Helper(work, home, [[str(db), "db0"]], {"WAM_BACKUP_STREAM_MEM": str(256 << 10)})
    data = h.read("db0")
    # the 3000-row transaction (one commit, ~9 MB of pages) went to the spill file as it was read, not to memory
    # first (Codex P2): the helper's peak memory stays near a bare Python's
    peak_kb = int([x for x in Path(f"/proc/{h.p.pid}/status").read_text().splitlines()
                   if x.startswith("VmHWM:")][0].split()[1])
    assert h.close() == 0
    hold.rollback()
    hold.close()
    out = tmp_path / "restored.db"
    out.write_bytes(data)
    assert _counts(out) == ("ok", 51, 3500)
    assert [p.name for p in work.iterdir()] == ["mods"]
    assert peak_kb < base_kb + 6144, (peak_kb, base_kb)          # holding the 9 MB would be ~13 MB over


def test_a_run_stopped_mid_stream_ends_the_helper_and_removes_its_container(tmp_path):
    """A backup that stops while a database streams (low disk, an error) closes the helper: it gets a broken pipe
    and ends, and its container is removed, never left writing (the tester saw one left running, #1492)."""
    home = tmp_path / "home"
    home.mkdir()
    _history(home / "state.db", 6000)
    env = {**os.environ, "PYTHONPATH": str(_mods(tmp_path)), "HERMES_HOME": str(home),
           "WAM_BACKUP_STREAM_DBS": json.dumps([[str(home / "state.db"), "db0"]])}
    removed = []
    s = DbStream([sys.executable, "-c", CODE], env, "research", gone=lambda: removed.append(1))
    r = s.open("db0")
    assert len(r.read(4096)) == 4096                  # the run stops here, with most of the database unread
    t0 = time.monotonic()
    s.close()
    assert s.p.returncode not in (None, 0) and removed == [1]
    assert time.monotonic() - t0 < 20
    with pytest.raises(HermesError):
        DbStream([sys.executable, "-c", "import sys; sys.exit(3)"], env, "research").sizes


# ---------------------------------------------------------------- a whole scheduled run, real restic

@pytest.fixture
def world(tmp_path):
    tools = write_tools(tmp_path / "tools")
    old = make_source(tmp_path, tools)
    new = make_fresh(tmp_path, tools)
    key = crypto.new_recovery_key()
    keylib.store_key(old.home, key)
    keyfile = tmp_path / "recovery.key"
    keyfile.write_text(crypto.encode_recovery_key(key) + "\n")
    keyfile.chmod(0o600)
    for b in (old, new):
        if RESTIC:
            b.env["WAM_RESTIC_BIN"] = RESTIC
        b.env["WAM_RESTIC_NO_INSTALL"] = "1"
        b.env["WAM_RESTIC_CACHE"] = str(b.base / "restic-cache")
    return {"tmp": tmp_path, "old": old, "new": new, "keyfile": keyfile, "repo": tmp_path / "repo"}


def _cli(bx, *argv):
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        code = bcli.main([*argv, "--json"], box=bx)
    finally:
        sys.stdout = old
    return code, json.loads(buf.getvalue().strip().splitlines()[-1])


def _work_bytes(box) -> int:
    root = Path(box.work_dir())
    n = 0
    for dp, _d, fns in os.walk(root):
        for fn in fns:
            try:
                n += os.lstat(os.path.join(dp, fn)).st_size
            except OSError:
                pass
    return n


@needs_restic
def test_a_box_with_less_free_disk_than_its_state_db_backs_up_and_restores_it(world, monkeypatch):
    """The issue's own check: state.db bigger than the free disk above the floor; the scheduled run completes and
    is verified, its peak extra disk is small, and the snapshot's state.db restores intact with the same counts."""
    fb = world["old"]
    home = fb.home / "agents/research/home"
    _history(home / "state.db", 12000)                                  # ~25 MB of history
    small = home / "sessions"
    small.mkdir(exist_ok=True)
    for i in range(300):                                                 # many small files, like a real agent
        (small / f"s{i}.json").write_text(json.dumps({"id": i, "text": "x" * 3000}))
    db_bytes = (home / "state.db").stat().st_size
    assert db_bytes > 20 << 20
    want = _counts(home / "state.db")
    floor = 64 << 20
    monkeypatch.setattr(capture, "MARGIN", 1 << 20)                     # the fixed margin scaled to this small box
    monkeypatch.setattr(snapshot, "FREE_POLL_SECONDS", 0.02)            # the low-disk watch looks often enough
    room = 12 << 20                                                      # free above the floor: < half of state.db
    code, r = _cli(fb.box(), "schedule", "set", "--path", str(world["repo"]))
    assert code == 0, r
    cfg = json.loads((fb.home / "backup.json").read_text())
    cfg["min_free_bytes"] = floor
    (fb.home / "backup.json").write_text(json.dumps(cfg))
    box = fb.box()
    box.disk_free = lambda p: floor + room - _work_bytes(box)           # a disk that fills as the work folder does
    code, r = _cli(box, "run", "--scheduled")
    assert code == 0, r
    assert r["verified"] is True and not r.get("stopped_low_disk"), r
    assert r["peak_extra_disk_bytes"] < 2 << 20, r["peak_extra_disk_bytes"]
    new = world["new"]
    code, rec = _cli(new.box(), "import", "--from-repo", "latest", "--path", str(world["repo"]), "--yes",
                     "--key-file", str(world["keyfile"]))
    assert code == 0, rec
    # the restored agent's state.db: hermes import put the snapshot's copy in place
    got = list((new.home / "agents" / "research" / "home").glob("state.db"))
    assert got, rec
    assert _counts(got[0]) == want
    assert json.loads((got[0].parent / "sessions" / "s7.json").read_text())["id"] == 7
