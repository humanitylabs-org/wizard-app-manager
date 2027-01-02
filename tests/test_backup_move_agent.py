"""Alongside -> standard on the same box: only the host Hermes' own data moves, apps and Files stay where they are
(#1853). `wam backup export` + `import` copied every app three times, so a real-sized box ran out of disk."""
import contextlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from backup_fakes import _w, hermes_home, make_fresh, write_tools  # noqa: E402
from wam import alongside_off, restore_lock  # noqa: E402
from wam.backup.capture import box_name  # noqa: E402
from wam.backup import cli as bcli, host_schedules, move_agent, restore  # noqa: E402

GB = 1 << 30


@pytest.fixture
def box(tmp_path, monkeypatch):
    for k, v in {"HOME": tmp_path / "proc-home", "WIZARD_OS_HOME": tmp_path / "proc-home/.wizard-os",
                 "RUNTIPI_ROOT": tmp_path / "proc-home/runtipi", "HERMES_HOME": tmp_path / "proc-home/.hermes",
                 "TMPDIR": tmp_path}.items():
        monkeypatch.setenv(k, str(v))
    b = make_fresh(tmp_path, write_tools(tmp_path / "tools"))
    hh = b.homedir / ".hermes"
    hermes_home(hh, wiring=False, messaging=True, marker="host",
                jobs=[{"id": "j1", "enabled": True, "state": "scheduled"},
                      {"id": "j2", "enabled": False, "state": "paused", "paused_at": "x"}])
    _w(hh / "hermes-agent" / "run_agent.py", "code checkout")
    _w(hh / "gateway.lock", "x")
    _w(hh / "skills/mine/run.sh", "#!/bin/sh\n").chmod(0o755)
    (hh / "link").symlink_to(hh / "config.yaml")
    # a host `hermes` launcher of the console-script shape, so wam runs it with its backup patch (as on a box)
    launcher = b.base / "hermes-launcher"
    launcher.write_text(f"#!{sys.executable}\nimport sys\nfrom hermes_cli.main import main\nsys.exit(main())\n")
    launcher.chmod(0o755)
    b.env["WIZARD_HERMES_BIN"] = str(launcher)
    b.hermes = hh
    b.agent = b.runtipi / "app-data/wizardapps/hermes-agent/data"
    return b


def run(b, *argv, bx=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = bcli.main([*argv, "--json"], box=bx or b.box())
    return code, json.loads(buf.getvalue().strip().splitlines()[-1])


def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): (p.lstat().st_mode, p.lstat().st_ino, p.lstat().st_mtime_ns,
                                             p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*")) if not p.name.endswith(("-shm", "-wal"))}


def sessions(home: Path) -> str:
    with contextlib.closing(sqlite3.connect(home / "state.db")) as db:
        return db.execute("select text from sessions").fetchone()[0]


def jobs(home: Path) -> dict:
    return {j["id"]: j["state"] for j in json.loads((home / "cron/jobs.json").read_text())["jobs"]}


def test_only_the_host_hermes_moves_and_nothing_else_is_touched(box):
    files = box.runtipi / "app-data/wizardapps/files-app"
    _w(files / "data/big", "app data")
    outside = {p: tree(p) for p in (files, box.runtipi / "media", box.hermes) if p.is_dir()}
    code, res = run(box, "move-agent", "--yes")
    assert code == 0, res
    assert sessions(box.agent) == "sessions of host"
    assert (box.agent / "memories/MEMORY.md").read_text() == "memory of host"
    assert (box.agent / "skills/mine/run.sh").stat().st_mode & 0o100
    assert jobs(box.agent) == {"j1": "paused", "j2": "paused"} and jobs(box.hermes)["j1"] == "scheduled"
    cfg = yaml.safe_load((box.agent / "config.yaml").read_text())
    assert cfg["marker"] == "host" and cfg["platforms"]["telegram"]["enabled"] is False
    assert cfg["terminal"]["cwd"] == "/new/box/workspace"                       # this box's wiring wins
    env = (box.agent / ".env").read_text()
    assert "API_SERVER_KEY=newmain-api-key" in env and "host-api-key" not in env and "host-provider" in env
    # what belongs to a machine stays that machine's
    assert (box.agent / "logs/agent.log").read_text() == "log of newmain"
    assert (box.agent / "plugins/wizard-os/plugin.py").read_text() == "wizard plugin of newmain"
    assert (box.agent / "plugins/own-plugin/plugin.py").read_text() == "own plugin of host"
    for gone in ("hermes-agent", "gateway.lock", "link"):
        assert not (box.agent / gone).exists()
    # the host's files, the apps and Files: the same files as before, none stopped, archived or rewritten
    assert outside == {p: tree(p) for p in outside}
    assert {c[1] for c in box.rt.calls} == {"hermes-agent:wizardapps"}
    assert not list((box.home / "restores").glob("*/agent-stage"))


def test_a_hermes_that_can_only_write_its_whole_archive_moves_too(box, tmp_path):
    box.env["WIZARD_HERMES_BIN"] = str(tmp_path / "tools/bin/hermes")
    code, res = run(box, "move-agent", "--yes")
    assert code == 0, res
    assert sessions(box.agent) == "sessions of host" and jobs(box.agent)["j1"] == "paused"


def test_undo_puts_the_container_agent_back_and_it_can_move_again(box):
    before = tree(box.agent)
    assert run(box, "move-agent", "--yes")[0] == 0
    code, res = run(box, "move-agent", "--yes")
    assert code == 1 and "already moved" in res["error"]
    code, res = run(box, "undo")
    assert code == 0 and res["digest_match"], res
    assert {k: v[3] for k, v in tree(box.agent).items()} == {k: v[3] for k, v in before.items()}
    assert sessions(box.hermes) == "sessions of host"
    assert run(box, "move-agent", "--yes")[0] == 0


def test_activate_waits_for_the_host_gateway_and_resumes_what_ran(box, monkeypatch):
    other = box.homedir / "elsewhere"                     # not where a Hermes home is by default
    box.hermes.rename(other)
    _w(box.home / alongside_off.HOST, json.dumps({"hermes_home": str(other)}))
    assert run(box, "move-agent", "--yes")[0] == 0
    _w(other / "gateway.pid", json.dumps({"pid": os.getpid()}))
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: b"hermes\0gateway\0run" if str(p).startswith("/proc/")
                        else real(p))
    code, res = run(box, "activate", "--old-is-off")
    assert code == 1 and str(other) in res["error"]
    (other / "gateway.pid").unlink()
    code, res = run(box, "activate", "--old-is-off")
    assert code == 0, res
    assert res["agents"]["hermes"]["resumed_jobs"] == ["j1"] and "telegram" in res["agents"]["hermes"]["enabled_messaging"]
    assert jobs(box.agent) == {"j1": "scheduled", "j2": "paused"}


def _crashed_agent(box) -> None:
    """The container agent's database as a killed engine leaves it: its last rows only in the -wal beside it."""
    db = sqlite3.connect(box.agent / "state.db")
    db.execute("pragma journal_mode=wal")
    db.execute("pragma wal_autocheckpoint=0")
    db.execute("create table only_here(x)")
    db.executemany("insert into only_here values (?)", [("y" * 3000,)] * 50)
    db.commit()
    kept = {n: (box.agent / n).read_bytes() for n in ("state.db", "state.db-wal", "state.db-shm")}
    db.close()
    for n, b in kept.items():
        (box.agent / n).write_bytes(b)


def _healthy(home: Path) -> list:
    with contextlib.closing(sqlite3.connect(home / "state.db")) as db:
        assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
        return sorted(r[0] for r in db.execute("select name from sqlite_master where type='table'"))


def test_a_database_never_meets_the_write_ahead_log_of_the_other_agent(box):
    """Left beside the moved state.db, the old agent's log was replayed into it: "malformed database schema"."""
    _crashed_agent(box)
    assert run(box, "move-agent", "--yes")[0] == 0
    assert _healthy(box.agent) == ["sessions"] and sessions(box.agent) == "sessions of host"
    _crashed_agent(box)                                   # now the moved agent dies the same way
    assert run(box, "undo")[0] == 0
    assert _healthy(box.agent) == ["only_here", "sessions"] and sessions(box.agent) == "sessions of newmain"


def _big(p: Path, size: int) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "wb") as f:
        f.truncate(size)                                  # takes no room here


def test_the_space_check_counts_the_agent_and_never_the_apps(box, monkeypatch):
    _big(box.runtipi / "app-data/wizardapps/files-app/data/huge", 60 * GB)
    _big(box.runtipi / "media/huge", 60 * GB)
    _w(box.hermes / "sessions/a.bin", "x" * (3 << 20))
    monkeypatch.setattr(move_agent, "_can_clone", lambda *a: False)
    before = tree(box.agent)
    box.free = move_agent.MARGIN + (2 << 20)              # not enough for the 3 MB file
    code, res = run(box, "move-agent", "--yes")
    assert code == 1 and "the main agent's copy" in res["error"] and "Nothing was changed" in res["error"]
    assert tree(box.agent) == before and not (box.home / "restores").exists() and box.rt.calls == []
    box.free = move_agent.MARGIN + (8 << 20)
    code, res = run(box, "move-agent", "--yes")
    assert code == 0, res
    assert 3 << 20 < res["copied"]["written"] < 4 << 20


def test_a_disk_that_shares_blocks_needs_no_room_for_the_files(box, monkeypatch):
    _w(box.hermes / "sessions/a.bin", "x" * (3 << 20))
    monkeypatch.setattr(move_agent, "_clone", lambda s, d: bool(Path(d).write_bytes(Path(s).read_bytes())) or True)
    box.free = move_agent.MARGIN + (2 << 20)
    code, res = run(box, "move-agent", "--yes")
    assert code == 0 and res["copied"]["shared_blocks"] and res["copied"]["written"] < 1 << 20, res
    assert (box.agent / "sessions/a.bin").stat().st_size == 3 << 20


def test_a_move_that_fails_while_copying_changes_nothing(box, monkeypatch):
    before = tree(box.agent)
    monkeypatch.setattr(move_agent, "_hand_over", lambda *a: (_ for _ in ()).throw(restore.RestoreError("no docker")))
    assert run(box, "move-agent", "--yes")[0] == 1
    assert tree(box.agent) == before and not (box.home / "restores").exists() and box.rt.calls == []


def test_it_waits_for_app_restarts_and_changes_nothing_when_they_go_on(box, monkeypatch):
    before = tree(box.agent)
    monkeypatch.setattr(restore_lock, "replacing", lambda *a, _r=restore_lock.replacing, **kw: _r(*a, timeout=0, **kw))
    with restore_lock.no_restore(box.runtipi):
        code, res = run(box, "move-agent", "--yes")
    assert code == 1 and "still restarting or updating apps" in res["error"]
    assert tree(box.agent) == before and not (box.home / "restores").exists() and box.rt.calls == []


def test_a_move_that_fails_half_way_is_put_back_by_undo(box, monkeypatch):
    before = {k: v[3] for k, v in tree(box.agent).items()}
    with monkeypatch.context() as m:
        m.setattr(move_agent.agentlib, "POST_IMPORT", "raise SystemExit('broken')")
        code, res = run(box, "move-agent", "--yes")
    assert code == 1 and "wam backup undo" in res["error"]
    code, res = run(box, "undo")
    assert code == 0, res
    assert {k: v[3] for k, v in tree(box.agent).items()} == before


def test_an_undo_that_failed_once_can_be_finished(box, monkeypatch):
    assert run(box, "move-agent", "--yes")[0] == 0
    real = restore.agent_digest

    def digest(a, *args, **kw):
        _w(a.home / "SOUL.md", "written while undo compared")
        return real(a, *args, **kw)
    with monkeypatch.context() as m:
        m.setattr(restore, "agent_digest", digest)
        assert run(box, "undo")[0] == 1
    _w(box.agent / "note-since.md", "used since")
    code, res = run(box, "undo")
    assert code == 0 and res["ok"], res
    root, journal = restore.last_restore(box.box())
    assert journal["status"] == "undone" and journal["undo_left_as_is"]["total"] == 1, journal["undo_left_as_is"]
    assert (box.agent / "note-since.md").read_text() == "used since"
    assert sessions(box.agent) == "sessions of newmain"
    assert run(box, "move-agent", "--yes")[0] == 0


def test_a_killed_copy_is_cleared_by_the_next_move(box):
    _w(box.home / "restores/20260101-000000-abcdef/agent-stage/state.db", "left over")
    _w(box.home / "restores/20260101-000001-abcdef/journal.json", "{}")
    assert run(box, "move-agent", "--yes")[0] == 0
    assert not (box.home / "restores/20260101-000000-abcdef").exists()
    assert (box.home / "restores/20260101-000001-abcdef").exists()


def test_it_refuses_where_there_is_nothing_to_move(box, tmp_path):
    code, res = run(box, "move-agent")                    # no terminal, no --yes
    assert code == 1 and "not confirmed" in res["error"]
    code, res = run(box, "move-agent", "--yes", "--hermes-home", str(tmp_path / "none"))
    assert code == 1 and "no host Hermes" in res["error"]
    code, res = run(box, "move-agent", "--yes", "--hermes-home", str(box.agent))
    assert code == 1 and "already is" in res["error"]
    box.rt.apps.pop("hermes-agent:wizardapps")
    code, res = run(box, "move-agent", "--yes")
    assert code == 1 and "wam bootstrap" in res["error"]
    _w(box.home / "alongside.json", json.dumps({"mode": "alongside", "agent": {"hermes_home": str(box.hermes)}}))
    code, res = run(box, "move-agent", "--yes")
    assert code == 1 and "wam alongside --off" in res["error"]
    assert box.rt.calls == []


# ---------------------------------------------------------------- the old Hermes' schedules (wizard-os#2081)

def _schedules(path: Path, rows: list[dict]) -> Path:
    _w(path, json.dumps({"jobs": rows, "updated_at": "x"}))
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path


def _rows(path: Path) -> dict:
    return {j["id"]: j for j in json.loads(path.read_text())["jobs"]}


def _on(path: Path) -> set:
    return {i for i, j in _rows(path).items() if j.get("enabled", True) and j.get("state") != "paused"}


@pytest.fixture
def scheduled(box):
    cron = {"schedule": {"kind": "cron", "expr": "* * * * *"}, "created_at": "2026-01-01T00:00:00+00:00"}
    box.was = [{"id": "j1", "enabled": True, "state": "scheduled", "next_run_at": "2026-01-01T00:01:00+00:00", **cron},
               {"id": "j2", "enabled": False, "state": "paused", "paused_at": "x", "paused_reason": "mine", **cron},
               {"id": "old", **cron}]                                       # written before `enabled` existed
    box.main = _schedules(box.hermes / "cron/jobs.json", box.was)
    box.coder = _schedules(box.hermes / "profiles/coder/cron/jobs.json", [{"id": "p1", "enabled": True}])
    return box


def test_activate_retires_the_old_schedules_and_undo_gives_them_back(scheduled):
    b = scheduled
    assert run(b, "move-agent", "--yes")[0] == 0
    assert _on(b.main) == {"j1", "old"}                                     # nothing changes before the owner's yes
    code, res = run(b, "activate", "--old-is-off")
    assert code == 0 and res["host_schedules_paused"] == 3, res
    assert _on(b.main) == _on(b.coder) == set() and _on(b.agent / "cron/jobs.json") == {"j1", "old"}
    assert b.main.stat().st_mtime == 1_700_000_000 == b.coder.stat().st_mtime    # not "added by the owner" (#1920)
    assert _rows(b.main)["j2"] == b.was[1] and json.loads(b.main.read_text())["updated_at"] == "x"
    assert run(b, "undo")[0] == 0
    back = _rows(b.main)
    assert back["j1"].pop("next_run_at") is None                            # a time that passed is not caught up on
    assert back["j1"] == {k: v for k, v in b.was[0].items() if k != "next_run_at"} and back["j2"] == b.was[1]
    assert _on(b.main) == {"j1", "old"} and _on(b.coder) == {"p1"} and "enabled" not in back["old"]
    assert run(b, "move-agent", "--yes")[0] == 0 and run(b, "activate", "--old-is-off")[0] == 0
    assert _on(b.main) == set()


def test_a_named_profile_waits_for_activate_too(scheduled):
    """#2079: one gateway runs the jobs and messaging of every profile, so none of them may start before activate."""
    b = scheduled
    _schedules(b.coder, [{"id": "p1", "enabled": True}, {"id": "p2", "enabled": False, "state": "paused"},
                         {"id": "p3", "enabled": True, "run_at": "past"}])
    _w(b.hermes / "profiles/coder/.env", "TELEGRAM_BOT_TOKEN=coder-token\n")
    _w(b.hermes / "profiles/plain/config.yaml", "model: {}  # mine\n")
    _w(b.hermes / "profiles/broken/cron/jobs.json", "{not json")
    copy = b.agent / "profiles"
    code, res = run(b, "move-agent", "--yes")
    assert code == 0, res
    assert _on(copy / "coder/cron/jobs.json") == set() and _on(b.agent / "cron/jobs.json") == set()
    assert yaml.safe_load((copy / "coder/config.yaml").read_text())["platforms"]["telegram"]["enabled"] is False
    assert (copy / "plain/config.yaml").read_text() == "model: {}  # mine\n"
    assert len(res["agent"]["notes"]) == 1 and "profile broken" in res["agent"]["notes"][0]
    assert _on(b.coder) == {"p1", "p3"}                                     # the host's own run on until activate
    (b.hermes / "profiles/broken/cron/jobs.json").unlink()
    (copy / "broken/cron/jobs.json").unlink()
    code, res = run(b, "activate", "--old-is-off")
    assert code == 0 and res["notes"] == [], res
    coder = res["agents"]["hermes"]["profiles"]["coder"]
    assert coder["resumed_jobs"] == ["p1"] and coder["expired_jobs"] == ["p3"]
    assert _on(copy / "coder/cron/jobs.json") == {"p1"} and _on(b.coder) == set()
    assert yaml.safe_load((copy / "coder/config.yaml").read_text())["platforms"]["telegram"]["enabled"] is True


def test_activate_resumes_nothing_when_the_old_schedules_cannot_be_paused(scheduled):
    b = scheduled
    assert run(b, "move-agent", "--yes")[0] == 0
    good = b.coder.read_text()
    b.coder.write_text("{not json")
    code, res = run(b, "activate", "--old-is-off")
    assert code == 1 and "nothing was activated" in res["error"]
    assert _on(b.agent / "cron/jobs.json") == set()
    b.coder.write_text(good)
    assert run(b, "activate", "--old-is-off")[0] == 0 and _on(b.coder) == set()
    assert run(b, "undo")[0] == 0 and _on(b.main) == {"j1", "old"}          # what the first try paused comes back too


def test_a_box_that_switched_before_is_settled_by_its_next_update(scheduled):
    b = scheduled
    assert run(b, "move-agent", "--yes")[0] == 0
    with pytest.MonkeyPatch.context() as m:                                 # the App Manager from before #2081
        m.setattr(host_schedules, "retire", lambda *a, **k: 0)
        assert run(b, "activate", "--old-is-off")[0] == 0
    later = {"id": "new", "enabled": True, "created_at": "2100-01-01T00:00:00Z"}
    _schedules(b.main, [*b.was, later])
    host_schedules.settle(b.box())
    assert _on(b.main) == {"new"} and _on(b.coder) == set()                 # his own since the switch is not touched
    rows = list(_rows(b.main).values())
    rows[0].update(enabled=True, state="scheduled", paused_at=None, paused_reason=None)
    _schedules(b.main, rows)
    host_schedules.settle(b.box())
    assert _on(b.main) == {"new", "j1"}                                     # once: what he resumes himself stays on


def test_alongside_gets_the_schedules_back_and_leaving_it_retires_them_again(scheduled):
    b = scheduled
    assert run(b, "move-agent", "--yes")[0] == 0 and run(b, "activate", "--old-is-off")[0] == 0
    aside = b.hermes.with_name(".hermes.wizardos-old-x")                    # also when an update had set it aside
    b.hermes.rename(aside)
    _w(b.home / "host-leftovers.json", json.dumps({"hermes": {"stage": "aside", "path": str(b.hermes),
                                                              "aside": str(aside)}}))
    host_schedules.settle(b.box(), host_runs=True)
    assert _on(aside / "cron/jobs.json") == {"j1", "old"}
    aside.rename(b.hermes)
    (b.home / "host-leftovers.json").unlink()
    host_schedules.settle(b.box())
    assert _on(b.main) == _on(b.coder) == set()


def test_a_second_switch_after_an_import_takes_over_what_the_first_one_paused(scheduled):
    """A switch by export and import, back with `wam alongside`, and then by `move-agent`."""
    b = scheduled
    first = b.home / "restores/20260101-000000-aaaaaa/journal.json"
    source = {"mode": "alongside", "hermes_home": str(b.hermes), "paths": {"wizard_home": str(b.home)}}
    _w(first, json.dumps({"kind": "import", "status": "restored", "activated_at": 1_790_000_000,
                          "manifest": {"name": box_name(b.box()), "source": source}}))
    host_schedules.settle(b.box())                                          # `wam alongside --off`
    assert _on(b.main) == _on(b.coder) == set()
    code, res = run(b, "move-agent", "--yes")
    assert code == 0 and res["active_before"]["cron"] == ["j1", "old"], res
    coder = b.agent / "profiles/coder/cron/jobs.json"
    assert res["active_before"]["profiles"]["coder"]["cron"] == ["p1"] and _on(b.main) == _on(coder) == set()
    assert run(b, "activate", "--old-is-off")[0] == 0 and _on(coder) == {"p1"}
    assert _on(b.agent / "cron/jobs.json") == {"j1", "old"} and _on(b.main) == set()
    assert run(b, "undo")[0] == 0 and _on(b.main) == set()                  # the agent of the first switch runs them
    host_schedules.settle(b.box(), host_runs=True)
    assert _on(b.main) == {"j1", "old"} and _on(b.coder) == {"p1"}


def test_a_copy_that_waits_for_activate_leaves_the_schedules_to_the_host(scheduled):
    b = scheduled
    _w(b.home / "restores/20260101-000000-aaaaaa/journal.json", json.dumps({
        "kind": "agent-move", "status": "restored", "activated_at": 1_790_000_000,
        "manifest": {"source": {"mode": "alongside", "hermes_home": str(b.hermes)}}}))
    last = b.home / "restores/last.json"
    assert not last.exists() and run(b, "move-agent", "--yes")[0] == 0
    host_schedules.settle(b.box())
    assert _on(b.main) == {"j1", "old"}
