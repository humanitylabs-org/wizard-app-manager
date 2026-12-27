"""Backup time budgets and stopping a run (#1828): a phase always ends by its own limit before the run's, a stopped run
leaves no restic behind, and a dead run's exclusive lock never locks the next run out."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from tests.test_backup_schedule import (RESTIC, _box, _cli, _repo_env, _set, isolated, needs_restic,  # noqa: F401
                                        world)
from wam import maintain
from wam.backup import capture, crypto, keys as keylib, restic, schedule, snapshot
from wam.backup.box import Box

ROOT = Path(__file__).resolve().parents[1]
CFG = {"every": "daily", "at": "03:30", "target": {"kind": "path", "path": "/x"}}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ---------------------------------------------------------------- the budgets

def test_the_whole_run_limit_covers_every_phase_limit():
    phases = schedule.CAPTURE_LIMIT + restic.FORGET_TIMEOUT + 2 * restic.CHECK_TIMEOUT + restic.STATS_TIMEOUT
    assert phases < schedule.RUN_LIMIT
    svc = schedule.unit_texts(CFG, "wam")["wizard-backup.service"]
    hours = int(re.search(r"^TimeoutStartSec=(\d+)h$", svc, re.M)[1])
    assert hours * 3600 == schedule.RUN_LIMIT
    # an app start is waited for at most 15 minutes, then restic gets its own grace
    assert int(re.search(r"^TimeoutStopSec=(\d+)min$", svc, re.M)[1]) * 60 >= 900 + 15 + restic.STOP_GRACE


def test_status_tells_a_caller_the_limits(tmp_path):
    st = schedule.show(Box(home=tmp_path / "h", runtipi_root=tmp_path / "r", env={"HOME": str(tmp_path)}))
    assert st["run_limit_seconds"] == schedule.RUN_LIMIT and st["stop_limit_seconds"] == schedule.STOP_LIMIT


def test_a_capture_past_its_limit_stops_and_leaves_time_for_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot, "FREE_POLL_SECONDS", 0.05)
    with pytest.raises(snapshot.CaptureTimeout, match="longer than"):
        with snapshot.PeakDisk([tmp_path], disk_free=lambda p: 1 << 50, max_seconds=0.2):
            time.sleep(10)
    with snapshot.PeakDisk([tmp_path], disk_free=lambda p: 1 << 50):       # no limit: a run in a terminal
        time.sleep(0.3)


def test_a_stop_during_an_apps_restart_still_starts_the_app(world, monkeypatch):
    bx, asked = _box(world["old"]), []
    start = bx.rt.start

    def interrupted(urn):
        asked.append(urn)
        if len(asked) == 1:
            raise snapshot.CaptureTimeout(1)
        return start(urn)
    monkeypatch.setattr(bx.rt, "start", interrupted)
    with pytest.raises(snapshot.CaptureTimeout), open(os.devnull, "wb") as out:
        capture.export(bx, plain_stream=out)
    assert len(asked) == 2 and bx.rt.app(asked[0])["app"]["status"] == "running"


# ---------------------------------------------------------------- stopping restic

FAKE = """#!{py}
import os, signal, sys, time
d = {d!r}
def end(*a):
    time.sleep(0.5)
    os.path.exists(d + "/lock") and os.remove(d + "/lock")
    sys.exit(130)
if "version" in sys.argv:
    print("restic 0.19.1"); sys.exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN if os.path.exists(d + "/stuck") else end)
open(d + "/lock", "w").write(str(os.getpid()))
time.sleep({seconds})
end() if os.path.exists(d + "/stuck") else os.remove(d + "/lock")
print("[]")
"""


def _fake_repo(tmp_path, seconds=60.0):
    f = tmp_path / "restic"
    f.write_text(FAKE.format(py=sys.executable, d=str(tmp_path), seconds=seconds))
    f.chmod(0o755)
    bx = Box(home=tmp_path / "h/.wizard-os", runtipi_root=tmp_path / "rt",
             env={"HOME": str(tmp_path / "h"), "PATH": "/usr/bin:/bin", "WAM_BACKUP_TEST": "1"})
    return restic.Repo(bx, {"kind": "path", "path": str(tmp_path / "repo")}, "pw", binary=str(f))


def _pid(tmp_path) -> int:
    for _ in range(200):
        try:
            return int((tmp_path / "lock").read_text())
        except (OSError, ValueError):
            time.sleep(0.05)
    raise AssertionError("the fake restic never started")


def test_a_phase_past_its_limit_lets_restic_drop_its_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(restic, "FORGET_TIMEOUT", 1.5)
    seen = []
    t = threading.Thread(target=lambda: seen.append(_pid(tmp_path)))
    t.start()
    with _fake_repo(tmp_path) as repo, pytest.raises(restic.ResticError, match="forget timed out"):
        repo.forget({"daily": 7}, host="h")
    t.join()
    assert not (tmp_path / "lock").exists() and not _alive(seen[0])


def test_a_restic_that_ignores_the_stop_is_killed_after_the_grace(tmp_path, monkeypatch):
    (tmp_path / "stuck").touch()
    monkeypatch.setattr(restic, "FORGET_TIMEOUT", 1.5)
    monkeypatch.setattr(restic, "STOP_GRACE", 0.5)
    t0 = time.monotonic()
    with _fake_repo(tmp_path) as repo, pytest.raises(restic.ResticError, match="forget timed out"):
        repo.forget({"daily": 7}, host="h")
    assert time.monotonic() - t0 < 20 and not _alive(_pid(tmp_path))


@pytest.mark.parametrize("signals", [1, 2])
def test_sigterm_to_wam_ends_restic_too_and_a_second_one_does_not_cut_it_short(tmp_path, signals):
    """Only wam is signalled, the way the Backup app or a plain `kill` does it."""
    _fake_repo(tmp_path)
    code = textwrap.dedent(f"""
        import sys; sys.path[:0] = [{str(ROOT)!r}]
        from pathlib import Path
        from tests.test_backup_time_budgets import _fake_repo
        from wam.backup import schedule
        with schedule._stop_on_sigterm(), _fake_repo(Path({str(tmp_path)!r})) as repo:
            repo.forget({{"daily": 7}}, host="h")
    """)
    p = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE, text=True)
    pid = _pid(tmp_path)
    for _ in range(signals):
        p.send_signal(signal.SIGTERM)
        time.sleep(0.02)
    err = p.communicate(timeout=30)[1]
    assert p.returncode == 1 and "stopped by signal 15" in err, err
    assert not _alive(pid) and not (tmp_path / "lock").exists()


def test_a_stopped_run_says_so_in_the_status(tmp_path, monkeypatch):
    bx = Box(home=tmp_path / "h", runtipi_root=tmp_path / "r", env={"HOME": str(tmp_path), "WAM_BACKUP_TEST": "1"})
    bx.home.mkdir()
    keylib.store_key(bx.home, crypto.new_recovery_key())

    def stopped(*a, **k):
        raise SystemExit("stopped by signal 15")
    monkeypatch.setattr(schedule, "open_repo", stopped)
    with pytest.raises(SystemExit):
        schedule._run(bx, CFG)
    st = schedule.read_status(bx)
    assert st["ok"] is False and st["kind"] == "Stopped" and "stopped before it finished" in st["error"]


# ---------------------------------------------------------------- boxes that already have the 6 h unit

@pytest.fixture
def units(tmp_path):
    calls = []
    bx = Box(home=tmp_path / "h/.wizard-os", runtipi_root=tmp_path / "rt",
             env={"HOME": str(tmp_path / "h"), "PATH": "/usr/bin:/bin", "WAM_BACKUP_TEST": "1",
                  "WAM_RESTIC_BIN": "/bin/true"}, systemctl=lambda a: calls.append(a) or True)
    d = schedule.unit_dir(bx)
    d.mkdir(parents=True)
    want = schedule.unit_texts(CFG, "%h/.local/bin/wam")
    old = want["wizard-backup.service"].replace(schedule.UNIT_LIMITS,
                                                "TimeoutStartSec=6h\nKillMode=control-group\n")
    assert "TimeoutStartSec=6h" in old
    (d / "wizard-backup.service").write_text(old)
    (d / "wizard-backup.timer").write_text(want["wizard-backup.timer"])
    return bx, d, old, want, calls


def test_a_shipped_6h_unit_is_corrected_by_an_update(units, monkeypatch):
    from wam.backup import cli as bcli
    bx, d, _, want, calls = units
    schedule.save(bx, CFG)
    monkeypatch.setattr(restic, "find", lambda box: "/bin/true")
    assert bcli.main(["restic-install", "--json"], box=bx) == 0       # install.sh runs this on every update
    assert (d / "wizard-backup.service").read_text() == want["wizard-backup.service"]
    assert calls == [["daemon-reload"]]
    assert schedule.refresh_units(bx, CFG) is False


def test_the_owners_own_changes_stay(units):
    bx, d, old, want, _ = units
    drop = d / "wizard-backup.service.d/override.conf"
    drop.parent.mkdir()
    drop.write_text("[Service]\nTimeoutStartSec=40h\n")
    timer = want["wizard-backup.timer"].replace("03:30", "01:10")
    (d / "wizard-backup.timer").write_text(timer)
    (d / "wizard-backup.service").write_text(old.replace("Nice=10", "Nice=3\nEnvironment=A=b"))
    assert schedule.refresh_units(bx, CFG) is True
    svc = (d / "wizard-backup.service").read_text()
    assert "Nice=3\nEnvironment=A=b\n" in svc and "TimeoutStartSec=88h\nTimeoutStopSec=20min\n" in svc
    assert "=6h" not in svc and svc.count("KillMode=") == 1
    assert drop.read_text() == "[Service]\nTimeoutStartSec=40h\n"
    assert (d / "wizard-backup.timer").read_text() == timer
    own = old.replace("TimeoutStartSec=6h", "TimeoutStartSec=30h")
    (d / "wizard-backup.service").write_text(own)
    assert schedule.refresh_units(bx, CFG) is False
    assert (d / "wizard-backup.service").read_text() == own


# ---------------------------------------------------------------- the nightly maintenance catch-up

def _catch_up(tmp_path, monkeypatch, start):
    monkeypatch.setattr(maintain, "backup_state", lambda h: {"state": "on", "status": {}, "every": "daily"})
    calls = []

    def runner(argv, **k):
        calls.append(argv)
        if "show" in argv:
            return subprocess.CompletedProcess(argv, 0, "loaded\n", "")
        return start(argv, **k)
    return maintain.backup_step(tmp_path, runner), calls


def test_the_catch_up_runs_the_backups_own_unit(tmp_path, monkeypatch):
    res, calls = _catch_up(tmp_path, monkeypatch, lambda a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    assert calls[-1] == ["systemctl", "--user", "start", "wizard-backup.service"] and res["result"] == "ok"
    res, _ = _catch_up(tmp_path, monkeypatch, lambda a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    assert res["result"] == "failed"


def test_a_long_catch_up_goes_on_while_maintenance_moves_on(tmp_path, monkeypatch):
    def slow(argv, timeout=None, **k):
        assert timeout < 3 * 3600         # the maintenance unit's own limit
        raise subprocess.TimeoutExpired(argv, timeout)
    res, _ = _catch_up(tmp_path, monkeypatch, slow)
    assert res["ran"] and res["result"] == "running"
    assert maintain._overall({"state": "current"}, res) == "ok"


# ---------------------------------------------------------------- real restic

def _stopped_prune(world):
    """A real `restic prune`, frozen (SIGSTOP) while it holds the repository's exclusive lock."""
    locks = world["repo"] / "locks"
    for _ in range(20):
        with _repo_env(world) as repo:
            p = subprocess.Popen([RESTIC, "prune"], env=repo.env(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            repo._note_started(p.pid)
            while p.poll() is None and not any(re.fullmatch(r"[0-9a-f]{64}", f) for f in os.listdir(locks)):
                time.sleep(0.001)
            if p.poll() is None:
                p.send_signal(signal.SIGSTOP)
                if [x["pid"] for x in repo.locks()] == [p.pid]:
                    return p
                p.kill()
            p.wait()
    raise AssertionError("never caught restic prune holding its lock")


@needs_restic
def test_a_dead_prunes_exclusive_lock_is_cleared_and_the_next_run_passes(world):
    """`cat config` with a lock was refused by it, so every later run failed before its stale-lock sweep."""
    assert _set(world)[0] == 0
    p = _stopped_prune(world)
    try:
        code, r = _cli(_box(world["old"]), "run", "--scheduled")       # its process lives: never removed
        assert code == 1 and r["kind"] == "Locked" and [x["pid"] for x in r["locks"]["left"]] == [p.pid], r
        assert r["locks"]["removed"] == [] and "snapshot" not in r
        with _repo_env(world) as repo:
            assert [(x["pid"], x["exclusive"]) for x in repo.locks()] == [(p.pid, True)]
    finally:
        p.kill()
        p.wait()
    code, r = _cli(_box(world["old"]), "run", "--scheduled")
    assert code == 0 and r["ok"] and [x["pid"] for x in r["locks"]["removed"]] == [p.pid], r
    with _repo_env(world) as repo:
        assert repo.locks() == []
